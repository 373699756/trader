"""Single machine rule set for opt-in naming audits and rename admission."""

from __future__ import annotations

import ast
import builtins
import keyword
import re
from dataclasses import dataclass
from types import MappingProxyType

from scripts.engineering.quality.files import SourceFile

BANNED_WORDS = frozenset({"store", "stores", "stored", "storage", "repository", "archive", "registry", "active"})
FIXED_CONTENT_FIELDS = MappingProxyType({
    ("src/trader/training/domain/evaluation/point_in_time_data_qualification.py", "PointInTimeDataQualificationReport", "daily_archive"):
        "Published qualification identity recursively includes this annotated canonical field.",
    ("src/trader/training/domain/evaluation/point_in_time_dataset.py", "PointInTimeDatasetManifest", "daily_archive_manifest_hash"):
        "Published dataset manifest identity includes this annotated canonical source digest field.",
    ("src/trader/training/domain/evaluation/tomorrow_historical.py", "TomorrowHistoricalSpec", "minimum_archive_coverage"):
        "Frozen research specification and all parent identities include this annotated canonical threshold field.",
    ("src/trader/training/application/tomorrow_daily_close_h1.py", "TomorrowDailyCloseH1FeatureBatch", "source_archive_hash"):
        "Published H1 feature-batch identity recursively includes this annotated canonical source digest field.",
    ("src/trader/training/application/tomorrow_daily_close_training.py", "DatasetManifest", "source_archive_hash"):
        "Published daily-close dataset codec and identity include this annotated canonical source digest field.",
    ("src/trader/training/application/tomorrow_historical_report.py", "TomorrowHistoricalGateMetrics", "archive_coverage"):
        "Published historical report identity recursively includes this annotated canonical coverage field.",
    ("src/trader/training/application/historical_backtest.py", "HistoricalBarBacktestReport", "archive"):
        "Published backtest report identity recursively includes this annotated canonical snapshot field.",
    ("src/trader/training/application/historical_backtest.py", "HistoricalBarBacktestReport", "archive_manifest"):
        "Published backtest report identity recursively includes this annotated canonical manifest field.",
})
VAGUE_NAMES = frozenset({"data", "obj", "manager"})
BUILTIN_NAMES = frozenset(dir(builtins))
_TECHNICAL_NAMES = MappingProxyType({
    name.lower(): name for name in ("SQLite", "LightGBM", "Http", "Json", "Api", "Tcn", "Qfq")
})
# Match complete components of PascalCase names, including consecutive acronyms.
_TECHNICAL_COMPONENT = re.compile(r"(?=[A-Z])(?i:" + "|".join(_TECHNICAL_NAMES) + r")(?=[A-Z0-9]|$)")
# These protocols describe imported modules and mirror their public functions.
MODULE_PROTOCOLS = frozenset({
    ("scripts/core/cli.py", "_ParserModule"),
    ("scripts/core/cli.py", "_CommandsModule"),
    ("scripts/core/cli.py", "_WorkerModule"),
    ("scripts/core/cli.py", "_ForegroundModule"),
    ("scripts/core/projections.py", "_Reporter"),
    ("scripts/core/projections.py", "_TextReporter"),
    ("tests/helpers/shared/tool_cli.py", "_BusinessCommands"),
    ("tests/helpers/shared/tool_cli.py", "_BusinessParser"),
})


@dataclass(frozen=True)
class NamingFinding:
    path: str
    line: int
    column: int
    scope: str
    name: str
    rule: str
    severity: str
    message: str
    kind: str = "module"


@dataclass(frozen=True)
class Symbol:
    name: str
    scope: str
    kind: str
    line: int
    column: int


def IsFixedContentField(source: SourceFile, symbol: Symbol) -> bool:
    """Recognize only the declared annotated field of an existing content contract."""
    key = (source.path, symbol.scope, symbol.name)
    if symbol.kind != "attribute" or key not in FIXED_CONTENT_FIELDS:
        return False
    for node in ast.parse(source.text).body:
        if isinstance(node, ast.ClassDef) and node.name == symbol.scope:
            return any(
                isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name)
                and member.target.id == symbol.name and member.target.lineno == symbol.line
                and member.target.col_offset == symbol.column
                for member in node.body
            )
    return False


def Words(name: str) -> tuple[str, ...]:
    return tuple(word.lower() for word in re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|_|$)|[A-Z]?[a-z]+|[A-Z]+|\d+", name))


def NameIssues(name: str, kind: str) -> tuple[tuple[str, str, str], ...]:
    issues: list[tuple[str, str, str]] = []
    if not name.isidentifier() or keyword.iskeyword(name):
        return (("NAME001", "error", "not a valid non-keyword identifier"),)
    words = set(Words(name))
    forbidden = words & BANNED_WORDS
    if forbidden:
        issues.append(("NAME002", "error", f"forbidden responsibility word: {', '.join(sorted(forbidden))}"))
    if kind not in {"method", "attribute"} and name in BUILTIN_NAMES and not (name.startswith("__") and name.endswith("__")):
        issues.append(("NAME003", "error", "shadows a Python builtin; fixed external contracts require review"))
    if name in {"l", "I", "O"}:
        issues.append(("NAME004", "error", "ambiguous single-letter name"))
    elif len(name) == 1 and name != "_":
        issues.append(("NAME005", "review", "confirm loop-index or mathematical meaning"))
    if name.strip("_").lower() in VAGUE_NAMES or words & {"manager", "artifact", "artifacts"}:
        issues.append(("NAME006", "review", "describe the actual responsibility; no automatic replacement"))
    if name.startswith("__") and name.endswith("__"):
        return tuple(issues)
    if name.startswith("__"):
        issues.append(
            ("NAME007", "review", "double prefix changes name mangling; do not introduce for ordinary privacy")
        )
    valid = True
    if kind == "constant":
        valid = re.fullmatch(r"_?[A-Z][A-Z0-9_]*", name) is not None
    elif kind == "alias":
        valid = re.fullmatch(r"_?(?:[A-Z][A-Za-z0-9]*|[a-z][a-z0-9_]*|[A-Z][A-Z0-9_]*)", name) is not None
    elif kind in {"class", "type"} or (kind == "function" and not name.startswith("_")):
        valid = re.fullmatch(r"_?[A-Z][A-Za-z0-9]*", name) is not None
    elif kind in {"function", "nested", "method", "attribute", "parameter"}:
        valid = re.fullmatch(r"_?[a-z][a-z0-9_]*|_", name) is not None
    elif kind != "module":
        valid = re.fullmatch(r"_?[a-z][a-z0-9_]*|_?[A-Z][A-Z0-9_]*|_", name) is not None
    else:
        valid = re.fullmatch(r"_?[a-z][a-z0-9_]*|__init__", name) is not None
    if not valid:
        issues.append(("NAME008", "error", f"invalid naming shape for {kind}"))
    elif kind in {"class", "type", "alias", "function"} and re.fullmatch(r"_?[A-Z][A-Za-z0-9]*", name):
        for match in _TECHNICAL_COMPONENT.finditer(name):
            spelling = match.group()
            expected = _TECHNICAL_NAMES[spelling.lower()]
            if spelling != expected:
                issues.append(("NAME012", "error", f"use {expected} instead of {spelling}"))
    if kind in {"parameter", "variable"} and name.startswith("_"):
        issues.append(("NAME009", "review", "underscore only for discarded values or required unused parameters"))
    return tuple(issues)


def _type_expression(value: ast.expr) -> bool:
    """Recognize type declarations without treating ordinary indexing or bit masks as aliases."""
    if isinstance(value, ast.Name):
        return value.id in {"str", "bytes", "float", "int", "bool", "date", "datetime"} or (
            value.id.lstrip("_")[:1].isupper() and not value.id.isupper()
        )
    if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name):
        return value.value.id in {"Literal", "Callable", "tuple", "dict", "list", "NDArray", "Sequence", "Mapping"}
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.BitOr):
        return _type_expression(value.left) and (
            _type_expression(value.right) or isinstance(value.right, ast.Constant) and value.right.value is None
        )
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in {"TypeVar", "ParamSpec"}


def Symbols(text: str) -> tuple[Symbol, ...]:
    result: list[Symbol] = []
    seen: set[tuple[str, str, str]] = set()

    def add(name: str, scope: str, kind: str, node: ast.AST) -> None:
        if not isinstance(node, (ast.stmt, ast.expr, ast.arg, ast.alias, ast.ExceptHandler, ast.pattern)):
            return
        key = (scope, name, kind)
        if key not in seen or kind in {"class", "function", "nested", "method"}:
            seen.add(key)
            result.append(Symbol(name, scope, kind, node.lineno, node.col_offset))

    def visit(node: ast.AST, scope: str, parent_kind: str) -> None:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "method" if parent_kind == "class" else "function"
            if kind == "function" and parent_kind != "module":
                kind = "nested"
            add(node.name, scope, kind, node)
            scope = f"{scope}.{node.name}" if scope else node.name
            parent_kind = kind
        elif isinstance(node, ast.arg):
            add(node.arg, scope, "parameter", node)
        elif (
            not scope and isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name) and not node.targets[0].id.isupper()
            and _type_expression(node.value)
        ):
            add(node.targets[0].id, scope, "type", node.targets[0])
            visit(node.value, scope, parent_kind)
            return
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and (
                isinstance(node.annotation, ast.Name)
                and node.annotation.id == "TypeAlias"
                or isinstance(node.annotation, ast.Attribute)
                and node.annotation.attr == "TypeAlias"
            )
        ):
            add(node.target.id, scope, "type", node.target)
            if node.value is not None:
                visit(node.value, scope, parent_kind)
            return
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            kind = (
                "constant"
                if node.id.isupper()
                else "global"
                if not scope
                else "attribute"
                if parent_kind == "class"
                else "variable"
            )
            add(node.id, scope, kind, node)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}:
                add(node.attr, scope.rpartition(".")[0], "attribute", node)
        elif isinstance(node, ast.alias) and node.asname:
            imported = node.name.rpartition(".")[2].lstrip("_")
            kind = "alias" if imported[:1].isupper() and not imported.isupper() else "variable"
            add(node.asname, scope, kind, node)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            add(node.name, scope, "variable", node)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            add(node.name, scope, "variable", node)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            add(node.rest, scope, "variable", node)
        for child in ast.iter_child_nodes(node):
            visit(child, scope, parent_kind)

    visit(ast.parse(text), "", "module")
    return tuple(result)


def _pytest_functions(path: str, tree: ast.Module) -> set[int]:
    if not path.startswith("tests/"):
        return set()
    lines: set[int] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name.startswith("test_") or (path.endswith("/conftest.py") and node.name.startswith("pytest_")):
            lines.add(node.lineno)
        for decorator in node.decorator_list:
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            if ast.unparse(target) in {"pytest.fixture", "fixture"}:
                lines.add(node.lineno)
    return lines


def _contract_member(path: str, symbol: Symbol) -> str | None:
    """Keep overrides visible for review without asking callers to break their interfaces."""
    if path == "scripts/download/company/company_http_audit.py" and symbol.scope == "_QuietHandler.log":
        if symbol.kind == "parameter" and symbol.name == "type":
            return "WSGIRequestHandler.log"
    if symbol.kind not in {"method", "attribute"}:
        return None
    if (
        path == "src/trader/infra/http_transport.py"
        and symbol.scope == "_IPv4FirstPool"
        and symbol.kind == "attribute"
        and symbol.name == "ConnectionCls"
    ):
        return "urllib3.connectionpool.HTTPSConnectionPool.ConnectionCls"
    if path in {"src/trader/infra/process_family.py", "src/trader/infra/atomic_files/json.py"}:
        if symbol.scope == "_WindowsCtypes" and symbol.name in {"WinDLL", "WinError"}:
            return "ctypes"
        if symbol.scope == "_WindowsKernel" and symbol.name in {
            "CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject", "CloseHandle",
            "TerminateJobObject", "QueryInformationJobObject", "MoveFileExW",
        }:
            return "Windows kernel32"
    if path == "tests/helpers/shared/module_boundaries.py" and symbol.scope in {"_ImportVisitor", "_ResourceCallVisitor"}:
        if symbol.name.startswith("visit_") and symbol.name[6:] in vars(ast):
            return "ast.NodeVisitor"
    if path in {
        "tests/infra/transport/unit/test_http_transport.py", "tests/recommendation/web/unit/test_complete_round_observation.py",
    } and symbol.scope.endswith(".Handler") and symbol.name == "do_GET":
        return "BaseHTTPRequestHandler"
    return None


def Audit(source: SourceFile) -> tuple[NamingFinding, ...]:
    findings: list[NamingFinding] = []
    tree = ast.parse(source.text)
    pytest_lines = _pytest_functions(source.path, tree)
    symbols = list(Symbols(source.text))
    for part in source.path.removesuffix(".py").split("/"):
        symbols.append(Symbol(part, "<path>", "module", 1, 0))
        if re.fullmatch(r"v\d+", part, re.IGNORECASE) and part.lower() not in {"v1", "v2", "v3", "v5"}:
            findings.append(
                NamingFinding(
                    source.path, 1, 0, "<path>", part, "NAME011", "error", "unapproved product profile directory"
                )
            )
    for symbol in symbols:
        kind = "nested" if symbol.kind == "function" and symbol.line in pytest_lines else symbol.kind
        if kind == "method" and (source.path, symbol.scope) in MODULE_PROTOCOLS:
            kind = "function"
        for rule, severity, message in NameIssues(symbol.name, kind):
            if rule == "NAME002" and IsFixedContentField(source, symbol):
                continue
            if (
                rule == "NAME012" and source.path == "src/trader/infra/sqlite_publication.py"
                and symbol.kind == "class" and not symbol.scope and symbol.name == "SqlitePublicationError"
            ):
                severity = "review"
                message = "company sync publishes this exception name in last_error"
            if rule in {"NAME003", "NAME008"} and (contract := _contract_member(source.path, symbol)):
                severity = "review"
                message = f"verify fixed spelling against {contract}"
            findings.append(
                NamingFinding(
                    source.path,
                    symbol.line,
                    symbol.column,
                    symbol.scope,
                    symbol.name,
                    rule,
                    severity,
                    message,
                    symbol.kind,
                )
            )
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "__all__" for target in targets):
                if isinstance(node.value, (ast.List, ast.Tuple)):
                    for item in node.value.elts:
                        if (
                            isinstance(item, ast.Constant)
                            and isinstance(item.value, str)
                            and item.value.startswith("_")
                            and not (source.path == "src/trader/__init__.py" and item.value == "__version__")
                        ):
                            findings.append(
                                NamingFinding(
                                    source.path,
                                    item.lineno,
                                    item.col_offset,
                                    "",
                                    item.value,
                                    "NAME010",
                                    "error",
                                    "private symbol exported in __all__",
                                )
                            )
    return tuple(findings)
