"""Repository-wide AST dependency layering and de-citing contract tests."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from paperx.cli import app
from paperx.cli.output import EXIT_USAGE
from paperx.sources.crossref import CrossRefSearcher

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO_ROOT / "paperx"


def _module_info(path: Path) -> tuple[str, str]:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        mod = ".".join(parts[:-1])
        pkg = mod
    else:
        mod = ".".join(parts)
        pkg = ".".join(parts[:-1])
    return mod, pkg


def _collect_imports(path: Path) -> tuple[set[str], set[str]]:
    """Return ``(top_level_packages, resolved_paperx_targets)`` imported by ``path``."""
    _mod, pkg = _module_info(path)
    pkg_parts = pkg.split(".")
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    top_level: set[str] = set()
    internal: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                top_level.add(name.split(".")[0])
                if name == "paperx" or name.startswith("paperx."):
                    internal.add(name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if not node.module:
                    continue
                mod = node.module
                top_level.add(mod.split(".")[0])
                if mod == "paperx" or mod.startswith("paperx."):
                    internal.add(mod)
            else:
                up = node.level - 1
                assert up < len(pkg_parts), f"relative import escapes package in {path}"
                base_parts = pkg_parts[: len(pkg_parts) - up]
                if node.module:
                    resolved = ".".join([*base_parts, node.module])
                    internal.add(resolved)
                else:
                    for alias in node.names:
                        if alias.name == "__version__":
                            internal.add(".".join(base_parts))
                        else:
                            internal.add(".".join([*base_parts, alias.name]))
                top_level.add("paperx")

    return top_level, internal


def _layer_of(mod_name: str) -> str:
    parts = mod_name.split(".")
    if len(parts) == 1:
        return "root"
    sub = parts[1]
    if sub in {"core", "sources", "fetch", "resolve", "cli"}:
        return sub
    if sub in {"texsource", "htmlsource"}:
        return "parsers"
    return "root"


def test_repository_layering_via_ast() -> None:
    allowed_internal_layers: dict[str, set[str]] = {
        "core": {"root", "core"},
        "parsers": {"root", "core"},
        "sources": {"root", "core", "sources"},
        "fetch": {"root", "core", "fetch"},
        "resolve": {"root", "core", "sources", "resolve"},
        "cli": {"root", "core", "parsers", "sources", "fetch", "resolve", "cli"},
        "root": {"root", "cli"},
    }

    py_files = sorted(PACKAGE_ROOT.rglob("*.py"))
    assert py_files, "expected Python files under paperx/"

    for path in py_files:
        mod_name, _pkg = _module_info(path)
        layer = _layer_of(mod_name)
        top_level, internal = _collect_imports(path)

        # Core and CLI output must remain pure stdlib (plus intra-package core imports).
        if layer == "core" or mod_name == "paperx.cli.output":
            third_party = top_level - sys.stdlib_module_names - {"paperx", "__future__"}
            assert not third_party, f"{mod_name} imports third-party packages: {sorted(third_party)}"

        for target in internal:
            if layer == "parsers" and _layer_of(target) == "parsers" and target != mod_name:
                raise AssertionError(f"{mod_name} must not cross-import parser {target}")
            target_layer = _layer_of(target)
            allowed = allowed_internal_layers[layer]
            assert target_layer in allowed, (
                f"layering violation: {mod_name} ({layer}) imports {target} ({target_layer}); "
                f"allowed={sorted(allowed)}"
            )

        # Within resolve/, only engine.py may import sources; supporting modules use SourceFactory.
        if layer == "resolve" and mod_name != "paperx.resolve.engine":
            src_imports = [t for t in internal if _layer_of(t) == "sources"]
            assert not src_imports, f"{mod_name} must not import sources directly: {src_imports}"

        # Keep CLI presentation/policy modules decoupled from sources/fetch/resolve/parsers.
        if mod_name in {"paperx.cli.output", "paperx.cli.policy", "paperx.cli.renderers"}:
            disallowed = [t for t in internal if _layer_of(t) not in {"core", "cli"}]
            assert not disallowed, f"{mod_name} imports upper layers: {disallowed}"
            if mod_name == "paperx.cli.output":
                assert not internal, f"cli.output must be pure stdlib, got {internal}"
            else:
                cli_targets = [t for t in internal if _layer_of(t) == "cli"]
                assert all(t == "paperx.cli.output" for t in cli_targets), (
                    f"{mod_name} may only import cli.output within cli, got {cli_targets}"
                )


def test_removed_cite_and_acm_surfaces_stay_absent(capsys) -> None:
    import paperx.resolve as resolve_pkg
    from paperx.resolve.models import ResolveResult

    assert not (PACKAGE_ROOT / "cite.py").exists()
    assert not (PACKAGE_ROOT / "sources" / "acm.py").exists()
    assert not (PACKAGE_ROOT / "resolve" / "export.py").exists()
    assert not hasattr(CrossRefSearcher, "get_bibtex_by_doi")

    for removed in ("format_bibtex", "format_ris", "make_citekey"):
        assert not hasattr(resolve_pkg, removed)

    res = ResolveResult(identifier="1706.03762")
    assert not hasattr(res, "bibtex")
    assert not hasattr(res, "ris")

    assert app.main(["resolve", "1706.03762", "--format", "bibtex"]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "--format" in err
