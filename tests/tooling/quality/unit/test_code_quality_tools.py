from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from scripts.engineering.quality.cli import Main
from scripts.engineering.quality.files import Change
from scripts.engineering.quality.files import ReadSources
from scripts.engineering.quality.files import SourceFile
from scripts.engineering.quality.files import WriteChanges
from scripts.engineering.quality.formatting import FormatSource
from scripts.engineering.quality.manifest import ParseManifest
from scripts.engineering.quality.naming import Audit
from scripts.engineering.quality.naming import NameIssues
from scripts.engineering.quality.naming import Symbols
from scripts.engineering.quality.naming import Words

CONFIG = Path(__file__).resolve().parents[4] / "pyproject.toml"


def _format(text: str) -> str:
    return FormatSource(SourceFile("scripts/sample.py", text.encode()), CONFIG).text


@pytest.mark.parametrize("count", [0, 1, 4, 5, 6])
@pytest.mark.format_tools
def test_parameter_threshold_and_idempotence(count: int) -> None:
    args = ", ".join(f"arg{index}" for index in range(count))
    source = f"def Load({args}):\n    pass\n\nLoad({args})\n"
    result = _format(source)
    assert ("def Load(\n" in result) == (count >= 5)
    assert ("\nLoad(\n" in result) == (count >= 5)
    assert ast.dump(ast.parse(result)) == ast.dump(ast.parse(source))
    assert _format(result) == result


@pytest.mark.format_tools
def test_short_parameters_collapse_and_exports_expand() -> None:
    result = _format('def Load(\n    one,\n    two,\n):\n    pass\n__all__ = ["Load", "Prices"]\n')
    assert "def Load(one, two):" in result
    assert '__all__ = [\n    "Load",\n    "Prices",\n]' in result


@pytest.mark.parametrize(
    "source",
    [
        'async def Load(self, a, /, b, *, c, **kwargs):\n    return "中文;文本"\n',
        'result = Load(Other(1, 2, 3, 4, 5), 2, 3, 4, key="中文")\n',
        'result = (lambda value: value)("中文")\n',
        "result = sum(item for item in items)\n",
        "result = Load(1,  # first\n 2,\n)\n",
        'values = [1, 2, 3]\ntext = """多行\n文字"""\n',
    ],
)
@pytest.mark.format_tools
def test_complex_syntax_preserves_ast_and_comments(source: str) -> None:
    result = _format(source)
    assert ast.dump(ast.parse(result)) == ast.dump(ast.parse(source))


@pytest.mark.parametrize("tail", ["", "Check()\n", "Check(first, second, third, fourth, fifth)\n"])
@pytest.mark.format_tools
def test_fstring_calls_do_not_borrow_later_parentheses(tail: str) -> None:
    source = 'print(f"added: {sorted((actual - expected).elements())}")\n' + tail
    result = _format(source)
    assert ast.dump(ast.parse(result)) == ast.dump(ast.parse(source))
    if "fifth" in tail:
        assert "Check(\n" in result


@pytest.mark.format_tools
def test_fstring_interpolation_and_real_nested_calls_stay_separate() -> None:
    source = '结果 = f"{Render(a, b, c, d, e):{Width(value)}}"\nFactory()(a, b, c, d, e)\n'
    result = _format(source)
    assert ast.dump(ast.parse(result)) == ast.dump(ast.parse(source))
    assert "Factory()(\n" in result


@pytest.mark.format_tools
def test_full_format_check_with_fstring_is_read_only(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = workspace / "scripts/example.py"
    path.write_text('text=f"{sorted(values)}"\nCheck()\n', encoding="utf-8")
    before = path.read_bytes()
    assert Main(["--format", "check", "--all"], root=workspace) == 1
    assert "would change: scripts/example.py" in capsys.readouterr().out
    assert path.read_bytes() == before


@pytest.mark.format_tools
def test_dynamic_exports_and_long_files_refused() -> None:
    with pytest.raises(ValueError, match="dynamic __all__"):
        _format("__all__ = BuildExports()\n")
    source = SourceFile("src/trader/long.py", ("# retained\n" * 1501).encode())
    with pytest.raises(ValueError, match="1500"):
        FormatSource(source, CONFIG)


@pytest.mark.parametrize(
    "name",
    [
        "active",
        "_active",
        "ActiveSnapshot",
        "is_active",
        "ACTIVE_COUNT",
        "PriceStore",
        "company_repository",
        "StoredRow",
        "Storage",
        "StorageProfile",
        "STORAGE_KIND",
        "sample_storage",
        "test_storage_choice",
        "PhysicalStores",
        "Archive",
        "REGISTRY",
    ],
)
def test_banned_word_variants(name: str) -> None:
    assert any(rule == "NAME002" for rule, _, _ in NameIssues(name, "variable"))


@pytest.mark.parametrize("name", ["RestorePrices", "inactive", "reactive", "Disk", "Models", "Artifacts", "history"])
def test_no_substring_bans(name: str) -> None:
    assert not any(rule == "NAME002" for rule, _, _ in NameIssues(name, "class"))


def test_fixed_content_field_permission_is_bound_to_its_annotated_declaration() -> None:
    path = "src/trader/training/application/tomorrow_daily_close_training.py"
    source = SourceFile(path, b"class DatasetManifest:\n    source_archive_hash: str\n\ndef Local(source_archive_hash):\n    archive = source_archive_hash\n    return archive\n")
    forbidden = [item for item in Audit(source) if item.rule == "NAME002"]
    assert {(item.scope, item.name) for item in forbidden} == {
        ("Local", "source_archive_hash"), ("Local", "archive"),
    }
    unrelated = SourceFile("src/trader/example.py", b"class DatasetManifest:\n    source_archive_hash: str\n")
    assert any(item.rule == "NAME002" for item in Audit(unrelated))
    unannotated = SourceFile(path, b"class DatasetManifest:\n    source_archive_hash = 'a'\n")
    assert any(item.rule == "NAME002" for item in Audit(unannotated))


def test_name_categories_and_external_literals() -> None:
    assert Words("HTTPActiveCache") == ("http", "active", "cache")
    assert NameIssues("class", "variable")[0][0] == "NAME001"
    assert any(rule == "NAME003" for rule, _, _ in NameIssues("list", "parameter"))
    for name, kind in (("Artifacts", "class"), ("ModelArtifact", "class"), ("parent_artifact_dir", "attribute")):
        assert any(rule == "NAME006" and severity == "review" for rule, severity, _ in NameIssues(name, kind))
    source = SourceFile(
        "scripts/example.py", b'from external import Registry\nvalue = {"active": "store"}\n# ActiveStore\n'
    )
    assert not Audit(source)
    findings = Audit(SourceFile("scripts/example.py", b'__all__ = ["_helper"]\n'))
    assert any(f.rule == "NAME010" for f in findings)


@pytest.mark.parametrize(("name", "expected"), [
    ("FitD25Lightgbm", "LightGBM"),
    ("ProjectLightGbmModel", "LightGBM"),
    ("_SqliteReader", "SQLite"),
    ("HTTPClient", "Http"),
    ("ReadJSON", "Json"),
    ("MarketAPIPort", "Api"),
    ("TrainTCN", "Tcn"),
    ("ParseQFQPrices", "Qfq"),
])
def test_technical_names_are_checked_in_audit_and_rename_admission(name: str, expected: str) -> None:
    issues = NameIssues(name, "class")
    assert any(rule == "NAME012" and severity == "error" and expected in message for rule, severity, message in issues)
    source = SourceFile("src/trader/example.py", f"class {name}: pass\n".encode())
    assert any(item.rule == "NAME012" and item.severity == "error" for item in Audit(source))


def test_technical_names_respect_case_boundaries_and_published_exception_identity() -> None:
    source = SourceFile("src/trader/example.py", b"""class SQLiteHttpApi: pass
class _LightGBMJsonReader: pass
def FitD25LightGBM(): pass
def ReadTcnQfqInputs(): pass
def Capitalize(): pass
def _read_sqlite(): pass
LIGHTGBM_MODEL = "Lightgbm"
""")
    assert not Audit(source)
    definition = b"class SqlitePublicationError(RuntimeError): pass\n"
    fixed = Audit(SourceFile("src/trader/infra/sqlite_publication.py", definition))
    assert [(item.rule, item.severity) for item in fixed] == [("NAME012", "review")]
    assert any(item.severity == "error" for item in Audit(SourceFile("src/trader/other.py", definition)))


def test_connection_override_name_is_reserved_for_urllib3_pool() -> None:
    path = "src/trader/infra/http_transport.py"
    declaration = b"class _IPv4FirstPool:\n    ConnectionCls = object\n"
    findings = Audit(SourceFile(path, declaration))
    assert [(item.rule, item.severity) for item in findings] == [("NAME008", "review")]
    for other in (
        SourceFile("src/trader/other.py", declaration),
        SourceFile(path, declaration.replace(b"_IPv4FirstPool", b"OtherPool")),
    ):
        assert any(item.rule == "NAME008" and item.severity == "error" for item in Audit(other))


def test_naming_audit_distinguishes_scopes_and_keeps_common_abbreviations() -> None:
    source = SourceFile("tests/example.py", b"""from concurrent.futures import TimeoutError as FutureTimeoutError
Row = tuple[str, int]
@pytest.fixture()
def sample_row():
    def make_row(idx, cnt, num, flag, ret, tmp):
        return idx, tmp
    return make_row
def bad_public():
    def BadLocal():
        pass
class Reader:
    def open(self):
        pass
    def test_BadName(self):
        pass
""")
    assert {(finding.name, finding.rule) for finding in Audit(source)} == {
        ("bad_public", "NAME008"), ("BadLocal", "NAME008"), ("test_BadName", "NAME008"),
    }


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "src/trader").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/trader/__init__.py").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return tmp_path


def _manifest(root: Path, path: str, name: str, new: str, scope: str = "", kind: str = "function") -> Path:
    sources = ReadSources(root, ("src/trader", "scripts", "tests"))
    symbols = Symbols((root / path).read_text())
    symbol = next(s for s in symbols if s.name == name and s.scope == scope and s.kind == kind)
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    document = {
        "base_commit": head,
        "files": [{"path": s.path, "sha256": s.digest} for s in sources],
        "renames": [
            {
                "path": path,
                "scope": scope,
                "kind": kind,
                "old": name,
                "new": new,
                "line": symbol.line,
                "column": symbol.column,
                "visibility": "internal" if new.startswith("_") else "public",
                "reason": "confirmed fixture interface",
            }
        ],
        "references": [],
    }
    output = root / "manifest.json"
    output.write_text(json.dumps(document), encoding="utf-8")
    return output


@pytest.mark.format_tools
def test_format_cli_preview_and_explicit_write(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = workspace / "scripts/example.py"
    path.write_text("result=Load(1,2,3,4,5)\n")
    before = path.read_bytes()
    assert Main(["--format", "preview", "scripts/example.py"], root=workspace) == 1
    assert "--- scripts/example.py" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert Main(["--format", "write", "scripts/example.py"], root=workspace) == 0
    assert "Load(\n" in path.read_text()
    assert Main(["--format", "check", "scripts/example.py"], root=workspace) == 0


@pytest.mark.format_tools
def test_rename_cross_module_preview_then_write(workspace: Path) -> None:
    source = workspace / "src/trader/prices.py"
    caller = workspace / "tests/consumer.py"
    source.write_text("def OldPrice(value):\n    return value + 1\n")
    caller.write_text("from trader.prices import OldPrice\nresult = OldPrice(value=2)\n")
    manifest = _manifest(workspace, "src/trader/prices.py", "OldPrice", "LoadPrice")
    before = source.read_bytes(), caller.read_bytes()
    assert Main(["--rename", "preview", "--manifest", str(manifest)], root=workspace) == 1
    assert before == (source.read_bytes(), caller.read_bytes())
    assert not (workspace / ".ropeproject").exists()
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert "def LoadPrice" in source.read_text()
    assert "LoadPrice(value=2)" in caller.read_text()
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 2


@pytest.mark.format_tools
def test_rename_parameter_only_correct_scope(workspace: Path) -> None:
    source = workspace / "scripts/example.py"
    source.write_text("def Load(old):\n    return old\ndef Other(old):\n    return old\nLoad(old=1)\nOther(old=2)\n")
    manifest = _manifest(workspace, "scripts/example.py", "old", "value", "Load", "parameter")
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert "Load(value=1)" in source.read_text()
    assert "Other(old=2)" in source.read_text()


@pytest.mark.parametrize("fault", ["hash", "commit", "collision", "banned", "string"])
@pytest.mark.format_tools
def test_rename_rejects_before_any_original_write(workspace: Path, fault: str) -> None:
    source = workspace / "scripts/example.py"
    source.write_text(
        "def OldPrice(value):\n    return value\ndef OtherPrice():\n    pass\n"
        + ('entry = "OldPrice"\n' if fault == "string" else "")
    )
    manifest = _manifest(
        workspace,
        "scripts/example.py",
        "OldPrice",
        "ActivePrice" if fault == "banned" else "OtherPrice" if fault == "collision" else "LoadPrice",
    )
    if fault == "hash":
        source.write_text(source.read_text() + "# later edit\n")
    if fault == "commit":
        document = json.loads(manifest.read_text())
        document["base_commit"] = "obsolete"
        manifest.write_text(json.dumps(document))
    before = source.read_bytes()
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 2
    assert source.read_bytes() == before


@pytest.mark.format_tools
def test_path_and_concurrent_edit_protection(workspace: Path) -> None:
    source = workspace / "scripts/example.py"
    source.write_text("value = 1\n")
    with pytest.raises(ValueError, match="unsafe"):
        ReadSources(workspace, ("../example.py",))
    sources = ReadSources(workspace, ("scripts",))
    source.write_text("value = 2\n")
    with pytest.raises(ValueError, match="changed"):
        WriteChanges(workspace, sources, (Change(sources[0], "value = 3\n"),))
    assert source.read_text() == "value = 2\n"
    (workspace / "scripts/link.py").symlink_to(source)
    with pytest.raises(ValueError, match="symlink"):
        ReadSources(workspace, ("scripts",))


def test_manifest_strict_schema() -> None:
    with pytest.raises(ValueError):
        ParseManifest('{"base_commit": "missing-files"}')


def test_manifest_validates_content_without_a_numbered_format() -> None:
    payload = {
        "base_commit": "a" * 40,
        "files": [{"path": "src/trader/example.py", "sha256": "b" * 64}],
        "renames": [{"path": "src/trader/example.py", "scope": "", "kind": "function", "old": "load_old",
                     "new": "LoadValues", "line": 1, "column": 0, "visibility": "public", "reason": "fixture"}],
        "references": [],
    }
    expected = ParseManifest(json.dumps(payload))
    assert expected.base_commit == payload["base_commit"]
    with pytest.raises(ValueError):
        ParseManifest(json.dumps({**payload, "version": 999}))
    payload["files"] = []
    with pytest.raises(ValueError):
        ParseManifest(json.dumps(payload))


@pytest.mark.parametrize(
    "kind,old,new,scope", [("method", "load_old", "load_prices", "Prices"), ("attribute", "_old", "_prices", "Prices")]
)
@pytest.mark.format_tools
def test_methods_and_attributes(workspace: Path, kind: str, old: str, new: str, scope: str) -> None:
    path = workspace / "scripts/example.py"
    path.write_text(
        "class Prices:\n    def __init__(self):\n        self._old = 1\n    def load_old(self):\n        return self._old\nresult = Prices().load_old()\n"
    )
    manifest = _manifest(workspace, "scripts/example.py", old, new, scope, kind)
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert all(symbol.name != old for symbol in Symbols(path.read_text()))


@pytest.mark.format_tools
def test_exports_and_explicit_string_reference(workspace: Path) -> None:
    path = workspace / "scripts/example.py"
    path.write_text('def OldPrice():\n    pass\n__all__ = ["OldPrice"]\nentry = "module.OldPrice"\n')
    manifest = _manifest(workspace, "scripts/example.py", "OldPrice", "LoadPrice")
    document = json.loads(manifest.read_text())
    document["references"] = [
        {
            "path": "scripts/example.py",
            "line": 4,
            "old": "module.OldPrice",
            "new": "module.LoadPrice",
            "reason": "registered entry",
        }
    ]
    manifest.write_text(json.dumps(document))
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert "OldPrice" not in path.read_text()


@pytest.mark.format_tools
def test_batch_relocates_child_after_parent_rename(workspace: Path) -> None:
    path = workspace / "scripts/example.py"
    path.write_text("class OldPrice:\n    def load_old(self):\n        return 1\nresult = OldPrice().load_old()\n")
    manifest = _manifest(workspace, "scripts/example.py", "OldPrice", "PriceWindow", kind="class")
    document = json.loads(manifest.read_text())
    symbol = next(s for s in Symbols(path.read_text()) if s.name == "load_old")
    document["renames"].append(
        {
            "path": "scripts/example.py",
            "scope": "OldPrice",
            "kind": "method",
            "old": "load_old",
            "new": "load_prices",
            "line": symbol.line,
            "column": symbol.column,
            "visibility": "public",
            "reason": "fixture method",
        }
    )
    manifest.write_text(json.dumps(document))
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert "PriceWindow().load_prices()" in path.read_text()


@pytest.mark.format_tools
def test_inherited_method_is_refused(workspace: Path) -> None:
    path = workspace / "scripts/example.py"
    path.write_text("class Prices(object):\n    def load_old(self):\n        return 1\n")
    manifest = _manifest(workspace, "scripts/example.py", "load_old", "load_prices", "Prices", "method")
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 2
    assert "load_old" in path.read_text()


@pytest.mark.format_tools
def test_rename_preserves_crlf(workspace: Path) -> None:
    path = workspace / "scripts/example.py"
    path.write_bytes(b"def OldPrice():\r\n    return 1\r\n")
    manifest = _manifest(workspace, "scripts/example.py", "OldPrice", "LoadPrice")
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 0
    assert path.read_bytes() == b"def LoadPrice():\r\n    return 1\r\n"


@pytest.mark.format_tools
def test_audit_json_is_read_only(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = workspace / "scripts/example.py"
    path.write_text("active_count = 1\n")
    before = path.read_bytes()
    assert Main(["--naming-audit", "--all", "--json"], root=workspace) == 1
    output = json.loads(capsys.readouterr().out)
    assert any(f["rule"] == "NAME002" for f in output["findings"])
    assert output["manifest_template"]["files"]
    assert path.read_bytes() == before


@pytest.mark.format_tools
def test_1500_line_boundary() -> None:
    text = "# retained\n" * 1500
    assert FormatSource(SourceFile("src/trader/example.py", text.encode()), CONFIG).text == text


@pytest.mark.format_tools
def test_single_export_tuple_preserves_required_comma() -> None:
    assert ast.dump(ast.parse(_format('__all__ = ("Load",)\n'))) == ast.dump(ast.parse('__all__ = ("Load",)\n'))


@pytest.mark.format_tools
def test_worker_timeout_and_version_failure_do_not_write(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.engineering.quality import cli

    path = workspace / "scripts/example.py"
    path.write_text("def OldPrice():\n    pass\n")
    manifest = _manifest(workspace, "scripts/example.py", "OldPrice", "LoadPrice")
    before = path.read_bytes()
    original_run = cli.subprocess.run

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "scripts.engineering.quality.rename_worker" in command:
            raise subprocess.TimeoutExpired(command, 300)
        return original_run(command, **kwargs)

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 2
    monkeypatch.setattr(cli, "version", lambda name: "0.0")
    assert Main(["--format", "write", "scripts/example.py"], root=workspace) == 2
    assert path.read_bytes() == before


def test_audit_exception_and_pattern_bindings() -> None:
    text = "try:\n    Work()\nexcept ValueError as active_error:\n    pass\nmatch value:\n    case {'key': active_value, **active_rest}:\n        pass\n"
    findings = Audit(SourceFile("scripts/example.py", text.encode()))
    assert {f.name for f in findings if f.rule == "NAME002"} == {"active_error", "active_value", "active_rest"}


def test_private_constants_are_not_discarded_variables() -> None:
    assert not Audit(SourceFile("scripts/example.py", b"_MAX_ATTEMPTS = 3\n"))


@pytest.mark.format_tools
def test_entry_metadata_blocks_python_only_rename(workspace: Path) -> None:
    path = workspace / "src/trader/example.py"
    path.write_text("def OldPrice():\n    pass\n")
    (workspace / "pyproject.toml").write_text('[project.scripts]\nentry = "trader.example:OldPrice"\n')
    manifest = _manifest(workspace, "src/trader/example.py", "OldPrice", "LoadPrice")
    assert Main(["--rename", "write", "--manifest", str(manifest)], root=workspace) == 2
    assert "OldPrice" in path.read_text()


@pytest.mark.format_tools
def test_partial_io_failure_reports_completed_files(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.engineering.quality import files

    for name in ("one.py", "two.py"):
        (workspace / "scripts" / name).write_text("value = 1\n")
    sources = ReadSources(workspace, ("scripts",))
    original_replace = files.os.replace

    def replace(source: Path, target: Path) -> None:
        if target.name == "two.py":
            raise OSError("fixture disk failure")
        original_replace(source, target)

    monkeypatch.setattr(files.os, "replace", replace)
    with pytest.raises(ValueError, match="completed=.*one.py.*failed=scripts/two.py"):
        WriteChanges(workspace, sources, tuple(Change(s, "value = 2\n") for s in sources))
    assert (workspace / "scripts/one.py").read_text() == "value = 2\n"
    assert (workspace / "scripts/two.py").read_text() == "value = 1\n"
    assert not tuple((workspace / "scripts").glob(".quality-*"))
