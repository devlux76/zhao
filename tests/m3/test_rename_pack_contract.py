import ast
from pathlib import Path

from zhao.packs import _REGISTRY
from zhao.read import Repo
from zhao.rename import preview_rename


def test_core_has_no_branches_on_language_names():
    root = Path(__file__).resolve().parents[2] / "src" / "zhao"
    language_names = {*_REGISTRY, "javascript"}
    violations = []
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if relative.parts[0] == "packs":
            continue
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, (ast.Compare, ast.MatchValue)) and any(
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and value.value in language_names
                for value in ast.walk(node)
            ):
                violations.append(f"{relative}:{node.lineno}")
    assert not violations, "Branches on language names: " + ", ".join(violations)


def test_rename_checks_go_variable_bindings_in_caller(build_indexed):
    ns = build_indexed({
        "helper/helper.go": b"package helper\nfunc Double(x int) int { return x * 2 }\n",
        "app.go": (
            b'package main\nimport "example.com/proj/helper"\n'
            b"var Triple = 3\n"
            b"func caller(x int) int { return helper.Double(x) }\n"
        ),
    })
    repo = Repo(ns.g, ns.repo)
    preview = preview_rename(repo, "helper/helper.go", "Double", "Triple")
    assert {(site["file"], site["kind"]) for site in preview.sites} == {
        ("helper/helper.go", "definition"),
        ("app.go", "use"),
    }
    assert preview.error_code == "collision"
