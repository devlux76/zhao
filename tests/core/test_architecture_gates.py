"""Static architecture and wheel-hygiene gates for the zero-pack core.

Implements ``docs/specs/pack-plugin-split-tests.md`` section 3:

1. ``zhao.sdk`` imports only the Python standard library and ``tree_sitter``.
2. No language marriage anywhere in ``src/zhao/`` (grammar/pack imports,
   ``getattr(pack, ...)`` probes, language-id / extension / filename literals).
3. Strict downward import DAG: every module imports first in a fresh process.
4. Built wheel metadata and archive hygiene.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "zhao"

LANGUAGE_IDS = {"python", "typescript", "javascript", "go", "elixir"}
PACK_EXTENSIONS = {".py", ".ts", ".tsx", ".go", ".ex", ".exs"}
LANGUAGE_FILENAMES = {"__init__.py"}
ALLOWED_SDK_IMPORTS = {"tree_sitter", "__future__"}
ALLOWED_WHEEL_REQUIREMENTS = {"tree-sitter", "ladybug", "mcp", "platformdirs"}


def _module_files() -> list[Path]:
    return sorted(SRC.glob("*.py"))


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    holders = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not isinstance(node, holders):
            continue
        body = getattr(node, "body", [])
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            ids.add(id(body[0].value))
    return ids


def _imported_modules(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield node.module or "", node.level


# --- 1. zhao.sdk purity ----------------------------------------------------


def test_sdk_imports_only_stdlib_and_tree_sitter():
    tree = ast.parse((SRC / "sdk.py").read_text(encoding="utf-8"))
    stdlib = set(sys.stdlib_module_names)
    violations: list[str] = []

    for module, level in _imported_modules(tree):
        if level:
            violations.append(f"relative import (level {level}) of {module!r}")
            continue
        top = module.split(".")[0]
        if top in ALLOWED_SDK_IMPORTS or top in stdlib:
            continue
        violations.append(f"forbidden import {module!r}")

    assert violations == [], "zhao.sdk purity violations: " + "; ".join(violations)


def test_sdk_has_no_private_core_imports():
    source = (SRC / "sdk.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for module, _level in _imported_modules(tree):
        assert not module.startswith("zhao"), f"sdk imports private core: {module}"
        assert module.split(".")[0] not in {"pytest", "ladybug", "mcp"}


# --- 2. zero language marriage in src/zhao --------------------------------


def test_no_grammar_or_pack_imports_in_core():
    violations: list[str] = []
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for module, _level in _imported_modules(tree):
            top = module.split(".")[0]
            if top.startswith(("tree_sitter_", "zhao_pack_")):
                violations.append(f"{path.name}: imports {module!r}")
    assert violations == []


def test_no_getattr_pack_probes_in_core():
    violations: list[str] = []
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            if not (isinstance(func, ast.Name) and func.id == "getattr"):
                continue
            target = node.args[0]
            if isinstance(target, ast.Name):
                label = target.id
            elif isinstance(target, ast.Attribute):
                label = target.attr
            else:
                label = ""
            if "pack" in label.lower():
                violations.append(f"{path.name}: getattr({label}, ...)")
    assert violations == []


def test_no_language_literals_in_core():
    violations: list[str] = []
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = _docstring_ids(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant):
                continue
            value = node.value
            if not isinstance(value, str) or id(node) in docstrings:
                continue
            if value in LANGUAGE_IDS:
                violations.append(f"{path.name}: language id literal {value!r}")
            elif value in PACK_EXTENSIONS:
                violations.append(f"{path.name}: extension literal {value!r}")
            elif value in LANGUAGE_FILENAMES:
                violations.append(f"{path.name}: filename literal {value!r}")
    assert violations == []


# --- 3. strict downward import DAG ---------------------------------------


def _module_name(path: Path) -> str:
    return "zhao" if path.stem == "__init__" else f"zhao.{path.stem}"


def test_every_module_imports_first_in_a_fresh_process():
    modules = [_module_name(path) for path in _module_files()]
    assert modules, "no core modules found"
    env = dict(os.environ)
    # Import through the candidate checkout's src (not src/zhao) and prove in
    # the subprocess that the module really came from this tree.
    env["PYTHONPATH"] = str(REPO / "src")
    expected_root = (REPO / "src" / "zhao").resolve()
    for order in (modules, list(reversed(modules))):
        for module in order:
            probe = (
                f"import {module} as _candidate\n"
                "from pathlib import Path\n"
                "assert Path(_candidate.__file__).resolve().is_relative_to("
                f"Path({str(expected_root)!r})), _candidate.__file__\n"
            )
            result = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=REPO,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert result.returncode == 0, (
                f"fresh import of {module} failed:\n{result.stderr}"
            )


# --- 4. pyproject + built wheel hygiene ----------------------------------


def _pyproject() -> dict:
    return tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))


def test_pyproject_declares_the_zero_pack_core():
    project = _pyproject()["project"]
    assert project["version"] == "0.2.0a1"
    assert project["requires-python"] == ">=3.14"
    names = {
        re.split(r"[<>=!~\[ ]", requirement, maxsplit=1)[0]
        for requirement in project["dependencies"]
    }
    assert names == ALLOWED_WHEEL_REQUIREMENTS
    assert not any(name.startswith("tree-sitter-") for name in names)
    assert "qdrant-client" not in names
    dev = {
        re.split(r"[<>=!~\[ ]", requirement, maxsplit=1)[0]
        for requirement in project["optional-dependencies"]["dev"]
    }
    assert {"pytest", "hypothesis", "hatchling", "build"} <= dev


def _build_wheel(out_dir: Path) -> Path:
    uv = shutil.which("uv")
    commands: list[list[str]] = []
    if uv is not None:
        base = [uv, "build", "--wheel", "--out-dir", str(out_dir)]
        # --no-build-isolation keeps the gate offline-friendly (hatchling is
        # a dev dependency); fall back to the isolated default if needed.
        commands.append(base + ["--no-build-isolation"])
        commands.append(base)
    commands.append(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(out_dir)]
    )
    errors: list[str] = []
    for command in commands:
        result = subprocess.run(
            command, cwd=REPO, capture_output=True, text=True, timeout=600
        )
        if result.returncode == 0:
            wheels = sorted(out_dir.glob("zhao-*.whl"))
            assert wheels, f"build produced no zhao wheel in {out_dir}"
            return wheels[0]
        errors.append(f"{' '.join(command)} -> {result.returncode}\n{result.stderr}")
    pytest.fail("could not build the core wheel:\n" + "\n".join(errors))


def test_built_wheel_contains_only_core_and_dist_info(tmp_path: Path):
    wheel = _build_wheel(tmp_path / "wheel")

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()

    assert names, "wheel is empty"
    for name in names:
        top = name.split("/", 1)[0]
        if top == "zhao":
            continue
        assert re.fullmatch(r"zhao-[^/]+\.dist-info", top), (
            f"unexpected wheel member {name!r}"
        )
    assert not any("spike" in name for name in names)
    assert not any("tree_sitter_" in name or "zhao_pack_" in name for name in names)


def test_built_wheel_metadata_lists_only_the_four_core_requirements(
    tmp_path: Path,
):
    wheel = _build_wheel(tmp_path / "wheel")

    with zipfile.ZipFile(wheel) as archive:
        metadata_name = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = archive.read(metadata_name).decode("utf-8")

    assert "Version: 0.2.0a1" in metadata
    requirements = re.findall(r"^Requires-Dist:\s*([A-Za-z0-9_.-]+)", metadata, re.M)
    core = [
        name
        for name, line in zip(
            requirements,
            [line for line in metadata.splitlines() if line.startswith("Requires-Dist:")],
        )
        if "extra ==" not in line
    ]

    assert set(core) == ALLOWED_WHEEL_REQUIREMENTS
    assert not any(name.startswith("tree-sitter-") for name in requirements)
    assert "qdrant-client" not in requirements

# --- 5. contained target I/O ----------------------------------------------


CONTAINED_MODULES = (
    "journal.py",
    "nav.py",
    "store.py",
    "indexer.py",
    "tx_commit.py",
    "rename.py",
)


def test_target_file_reads_go_through_fsio():
    """Target reads in transactional modules must use ``zhao.fsio``."""
    violations: list[str] = []
    for name in CONTAINED_MODULES:
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "read_bytes":
                violations.append(f"{name}:{node.lineno}: Path.read_bytes")
    assert violations == [], "uncontained target reads: " + "; ".join(violations)


# --- 6. no global store lock ----------------------------------------------


def test_no_store_lock_in_core():
    """#199 phase 5: no store-wide lock; writers serialize on ``store.writer_lock``."""
    violations: list[str] = []
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "lock"
                and ast.unparse(node.value).endswith("store")
            ):
                violations.append(f"{path.name}:{node.lineno}: store.lock")
            name = None
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            if name == "repo_lock":
                violations.append(f"{path.name}:{node.lineno}: repo_lock")
    assert violations == [], "global store lock still in use: " + "; ".join(violations)
