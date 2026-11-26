#!/usr/bin/env python
"""Elixir resolution validation against a real corpus (elixir-pack.md §9).

Read-only validation of the Elixir pack built on this repo's own engine: the
harness activates a corpus repo, indexes it, and reports ``where`` / ``uses``
/ ``impact`` for the five acceptance symbols pinned in
``docs/specs/elixir-pack.md`` §9, plus a repo summary and the unresolved refs
grouped by ``target_name``.

NEVER WRITES TO THE CORPUS. The graph store always lives in an explicit state
directory OUTSIDE the corpus: ``--state-dir`` when given, otherwise a fresh
``tempfile.mkdtemp``. Activation refuses a state dir nested inside ``--repo``
so a bad invocation cannot drop store files into the tree under test.
Indexing is a read pass over the corpus (``zhao.indexer.index_repo``); the
harness creates no file under ``--repo`` and ``--self-check`` asserts that
exactly (the corpus listing must be byte-identical before and after).

Usage:
  uv run python eval/elixir_resolution/run.py --repo PATH
  uv run python eval/elixir_resolution/run.py --repo PATH --state-dir PATH
  uv run python eval/elixir_resolution/run.py --repo PATH --json
  uv run python eval/elixir_resolution/run.py --repo PATH --depth 3
  uv run python eval/elixir_resolution/run.py --self-check [--json]

The pinned symbols come from the acceptance spec ``docs/specs/elixir-pack.md``
§9 ("Validation symbols"): MiraiRedux.HotLoad/load/2,
MiraiRedux.Relay.Unsent/note/2, MiraiRedux.Executive.Turn,
MiraiRedux.Life.Hand, MiraiRedux.Alarm/normalize_at/1.

Exit code 0 iff the run completed; self-check failures exit 1.
"""

import argparse
import json
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from zhao.graph import _rows
from zhao.indexer import index_repo
from zhao.read import activate_repo, impact, status, uses, where

# docs/specs/elixir-pack.md §9, "Validation symbols (where/uses/impact)".
PINNED_SYMBOLS = (
    "MiraiRedux.HotLoad/load/2",
    "MiraiRedux.Relay.Unsent/note/2",
    "MiraiRedux.Executive.Turn",
    "MiraiRedux.Life.Hand",
    "MiraiRedux.Alarm/normalize_at/1",
)
UNRESOLVED_TOP = 20

_UNRESOLVED_QUERY = (
    "MATCH (r:Ref) WHERE r.resolved = false RETURN r.target_name"
)


def _index_corpus(repo: Path, state_dir: Path, per_file: bool = False):
    """Activate + index a corpus, returning (Repo, IndexReport).

    ``per_file`` pre-seeds one dummy File row so ``index_repo`` takes the
    per-file transactional path instead of the bulk CSV COPY — the
    workaround for bug 41a8f6f (COPY mis-parses quote-bearing ref targets
    that a mixed-language corpus may carry, e.g. Python scripts). The two
    paths are shape-identical for the Elixir pack (conformance suite
    ``test_pack_bulk_equals_incremental``).
    """
    activated = activate_repo(Path(repo), state_dir=Path(state_dir))
    if per_file:
        from zhao.graph import _rows

        _rows(
            activated.graph,
            "MERGE (f:File {path: '.zhao-seed'}) "
            "SET f.lang='python', f.sha256='seed', f.mtime_ns=0, f.size=0, "
            "f.indexed_at=0",
        )
    report = index_repo(Path(repo), activated.graph)
    return activated, report


def _close(repo) -> None:
    """Best-effort store close; never masks a real failure."""
    try:
        repo.graph.conn.close()
    except Exception:  # pragma: no cover - shutdown hygiene only
        pass
    try:
        repo.graph.db.close()
    except Exception:  # pragma: no cover - shutdown hygiene only
        pass


def _unresolved_by_target(repo, limit: int = UNRESOLVED_TOP) -> list[dict]:
    """Unresolved refs grouped by target_name, most frequent first."""
    rows = _rows(repo.graph, _UNRESOLVED_QUERY)
    counts = Counter(name for (name,) in rows)
    return [
        {"target_name": name, "count": count}
        for name, count in counts.most_common(limit)
    ]


def _symbol_block(repo, name: str, depth: int) -> dict:
    return {
        "where": where(repo, name),
        "uses": uses(repo, name),
        "impact": impact(repo, name, depth),
    }


def _collect(repo, report, depth: int) -> dict:
    symbols = {name: _symbol_block(repo, name, depth) for name in PINNED_SYMBOLS}
    return {
        "repo": str(repo.root),
        "index": asdict(report),
        "status": status(repo),
        "unresolved_top": _unresolved_by_target(repo),
        "depth": depth,
        "symbols": symbols,
        "pinned_missing": [
            name for name in PINNED_SYMBOLS if not symbols[name]["where"]
        ],
    }


def _print_symbol(name: str, block: dict, depth: int) -> None:
    print(f"== {name} ==")
    print("  where:")
    if block["where"]:
        for sym in block["where"]:
            print(
                f"    {sym['file']}:{sym['start_byte']}-{sym['end_byte']} "
                f"{sym['kind']} {sym['name_path']}"
            )
    else:
        print("    (none)")
    print("  uses:")
    if block["uses"]:
        for hit in block["uses"]:
            print(
                f"    {hit['file']}:{hit['start_byte']}-{hit['end_byte']} "
                f"in {hit['in_symbol']}"
            )
    else:
        print("    (none)")
    impact_layers = block["impact"]
    print(f"  impact (depth={depth}):")
    if impact_layers:
        for i, layer in enumerate(impact_layers):
            print(f"    layer {i}: {', '.join(layer)}")
    else:
        print("    (none)")


def _print_human(data: dict) -> None:
    idx = data["index"]
    st = data["status"]
    print("== repo summary ==")
    print(f"  repo:  {data['repo']}")
    print(
        f"  files={st['files']} symbols={st['symbols']} refs={st['refs']} "
        f"unresolved={st['unresolved']} stale={len(st['stale'])}"
    )
    print(
        f"  index run: indexed={idx['indexed']} skipped={idx['skipped']} "
        f"removed={idx['removed']} symbols={idx['symbols']} refs={idx['refs']} "
        f"unresolved={idx['unresolved']}"
    )
    print("  unresolved by target_name (top %d):" % UNRESOLVED_TOP)
    if data["unresolved_top"]:
        for row in data["unresolved_top"]:
            print(f"    {row['count']:6d}  {row['target_name']}")
    else:
        print("    (none)")
    for name in PINNED_SYMBOLS:
        _print_symbol(name, data["symbols"][name], data["depth"])
    if data["pinned_missing"]:
        print(
            "WARNING: pinned symbol(s) not found by where: "
            + ", ".join(data["pinned_missing"])
        )


def _run_repo(args) -> int:
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: --repo is not a directory: {repo}", file=sys.stderr)
        return 1

    temporary_state = args.state_dir is None
    state = (
        Path(tempfile.mkdtemp(prefix="zhao-elixir-resolution-"))
        if temporary_state
        else Path(args.state_dir).resolve()
    )
    if state == repo or state.is_relative_to(repo):
        print(
            f"error: state dir must live outside --repo (never write to the "
            f"corpus): {state}",
            file=sys.stderr,
        )
        return 1
    state.mkdir(parents=True, exist_ok=True)

    activated = None
    try:
        activated, report = _index_corpus(repo, state, per_file=args.per_file)
        data = _collect(activated, report, args.depth)
        data["state_dir"] = str(state)
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            _print_human(data)
        return 0
    except Exception as exc:  # a run that cannot finish is a failure
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if activated is not None:
            _close(activated)
        if temporary_state:
            shutil.rmtree(state, ignore_errors=True)


# --- self-check ------------------------------------------------------------

# Single-segment outer module names keep the corpus hermetic and fully
# resolvable for every shape under test. (Dotted module name_paths are only
# asserted through `where` on the nested module; qualified/capture targets are
# dot-free by construction.)
_SELF_CHECK_FILES = {
    # multi-clause defp with guards + bare callers (spec §9 alarm.ex case)
    "alpha.ex": """\
defmodule Alpha do
  def public_two(a, b), do: a + b

  defp pick(n) when is_integer(n) and n > 0, do: n
  defp pick(n) when is_integer(n), do: -n

  def use_pick(n) do
    pick(n) + pick(n - 1)
  end
end
""",
    # alias + qualified caller + &Mod.fun/2 capture (spec §9 hot_load/life)
    "beta.ex": """\
defmodule Beta do
  alias Alpha

  def run(x, y) do
    Alpha.public_two(x, y)
  end

  def capture, do: &Alpha.public_two/2
end
""",
    # __MODULE__ value/call + a nested defmodule (spec §9 store/executive)
    "gamma.ex": """\
defmodule Gamma do
  defmodule Inner do
    def ping, do: :pong
  end

  def tag, do: :gamma
  def self_ref, do: __MODULE__.tag()
  def module_value, do: __MODULE__
end
""",
}


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def _callers(repo, name: str) -> set:
    return {hit["in_symbol"] for hit in uses(repo, name)}


def _run_self_check(as_json: bool) -> int:
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    with tempfile.TemporaryDirectory(prefix="zhao-elixir-selfcheck-") as td:
        base = Path(td)
        corpus = base / "corpus"
        state = base / "state"
        corpus.mkdir()
        for filename, source in _SELF_CHECK_FILES.items():
            (corpus / filename).write_text(source, encoding="utf-8")

        before = _tree(corpus)
        activated = None
        try:
            activated, _report = _index_corpus(corpus, state)
            repo = activated

            for name in (
                "Alpha",
                "Alpha/public_two/2",
                "Alpha/pick/1",
                "Beta/run/2",
                "Beta/capture/0",
                "Gamma",
                "Gamma.Inner",
                "Gamma/tag/0",
            ):
                found = where(repo, name)
                check(
                    f"where {name}",
                    bool(found),
                    ", ".join(sym["name_path"] for sym in found) or "not found",
                )

            merged = where(repo, "Alpha/pick/1")
            check(
                "multi-clause defp merged into one symbol",
                len(merged) == 1,
                f"{len(merged)} symbol(s)",
            )

            pick_uses = uses(repo, "Alpha/pick/1")
            pick_callers = {hit["in_symbol"] for hit in pick_uses}
            check(
                "bare callers use guarded defp",
                "Alpha/use_pick/1" in pick_callers and len(pick_uses) == 4,
                f"{len(pick_uses)} uses: "
                + (", ".join(sorted(str(c) for c in pick_callers)) or "none"),
            )

            two_callers = _callers(repo, "Alpha/public_two/2")
            check(
                "alias-qualified caller uses aliased module",
                "Beta/run/2" in two_callers,
                ", ".join(sorted(str(c) for c in two_callers)) or "no callers",
            )
            check(
                "&Mod.fun/2 capture uses aliased module",
                "Beta/capture/0" in two_callers,
                ", ".join(sorted(str(c) for c in two_callers)) or "no callers",
            )
            tag_callers = _callers(repo, "Gamma/tag/0")
            check(
                "__MODULE__.call uses the enclosing module",
                "Gamma/self_ref/0" in tag_callers,
                ", ".join(sorted(str(c) for c in tag_callers)) or "no callers",
            )
            module_callers = _callers(repo, "Gamma")
            check(
                "bare __MODULE__ value uses the module symbol",
                "Gamma/module_value/0" in module_callers,
                ", ".join(sorted(str(c) for c in module_callers)) or "no callers",
            )

            after = _tree(corpus)
            check(
                "corpus listing unchanged by indexing",
                after == before,
                f"before={len(before)} after={len(after)} entries",
            )
            check(
                "state dir lives outside the corpus",
                not state.resolve().is_relative_to(corpus.resolve()),
                str(state),
            )
        except Exception as exc:
            check("self-check ran", False, f"{type(exc).__name__}: {exc}")
        finally:
            if activated is not None:
                _close(activated)

    ok = all(c["ok"] for c in checks)
    if as_json:
        print(json.dumps({"self_check": True, "ok": ok, "checks": checks}, indent=2))
    else:
        print("== elixir resolution self-check ==")
        for c in checks:
            mark = "PASS" if c["ok"] else "FAIL"
            line = f"  {mark} {c['name']}"
            if c["detail"]:
                line += f" — {c['detail']}"
            print(line)
        print(f"SELF-CHECK: {'PASS' if ok else 'FAIL'} ({len(checks)} checks)")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--repo", help="Elixir project root to index (read-only)")
    ap.add_argument(
        "--state-dir",
        help="graph store directory (default: fresh temp dir outside --repo)",
    )
    ap.add_argument("--json", action="store_true", help="emit one JSON document")
    ap.add_argument(
        "--self-check",
        action="store_true",
        help="run the hermetic self-test instead of a corpus run",
    )
    ap.add_argument(
        "--depth", type=int, default=2, help="impact BFS depth (default 2)"
    )
    ap.add_argument(
        "--per-file",
        action="store_true",
        help="index via the per-file transactional path (bug 41a8f6f "
        "workaround for quote-bearing ref targets in mixed-language corpora)",
    )
    args = ap.parse_args()

    if args.self_check:
        if args.repo is not None:
            ap.error("--self-check cannot be combined with --repo")
        return _run_self_check(args.json)
    if args.repo is None:
        ap.error("--repo PATH is required (or use --self-check)")
    if args.depth < 1:
        ap.error("--depth must be >= 1")
    return _run_repo(args)


if __name__ == "__main__":
    sys.exit(main())