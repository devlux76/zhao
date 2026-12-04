#!/usr/bin/env python
"""Go resolution characterization (language-abstraction.md §3, third-language validation).

Indexes the curated Go corpus (hermetic tmp copies + tmp stores — the corpus is
never touched), compares EVERY stored ref against the hand-listed ground truth
in manifest.json, and reports:

  precision = correct resolutions / all resolutions   (gate: 100%, zero FP)
  recall    = correct resolutions / resolvable refs   (REPORTED, not gated:
              Go is a minimal wave-1 start, not a recall-complete language)

Must-stay-unresolved refs count toward PRECISION (a false resolution fails it).
Coverage is enforced both ways: every manifest entry must match exactly one
stored ref and vice versa (keys are (file, target_name, in_symbol)).

Qualified Go calls are stored as ``qualifier__Func`` (dot-free; the shared core
refuses dotted names). The pack's virtual import site turns the qualifier into
a conservative import-path -> exactly-one-repo-file mapping; see eval/go_resolution/manifest.json
for the hand-verified ground truth of every case.

Usage:
  uv run python eval/go_resolution/run.py          # human report
  uv run python eval/go_resolution/run.py --json   # machine-readable summary

Exit code 0 iff the precision/coverage gate passes; 1 otherwise.
"""

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from zhao.graph import _rows, init_schema, open_graph
from zhao.indexer import index_repo

HERE = Path(__file__).resolve().parent
PRECISION_GATE = 1.0  # hard: zero false positives
RECALL_GATE = None  # reported only (minimal Go pack, wave-1 characterization)
MIN_RESOLVABLE = 4  # guards against a vacuously-passing tiny corpus

_REF_QUERY = (
    "MATCH (r:Ref) "
    "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
    "OPTIONAL MATCH (r)-[:USES]->(t:Symbol) "
    "RETURN r.file, r.target_name, r.start_byte, enc.name_path, t.file, t.name_path"
)


def _collect(repo_root: Path, store_path: Path):
    g = open_graph(store_path)
    init_schema(g)
    report = index_repo(repo_root, g)
    return _rows(g, _REF_QUERY), report


def _evaluate(lang: str, section: dict, tmp: Path, *, dump: bool = False) -> dict:
    work = tmp / lang
    shutil.copytree(HERE / section["root"], work / "repo")
    rows, report = _collect(work / "repo", work / "store")

    # A (file, target_name, in_symbol) key can name several refs (a signature
    # may mention int in both parameter and result); count pins how many
    # occurrences the manifest expects.
    actual: dict = {}
    for f, tn, _sb, enc, tf, tnp in rows:
        key = (f, tn, enc)
        target = None if tf is None else {"file": tf, "name_path": tnp}
        actual.setdefault(key, []).append(target)

    expected: dict = {}
    for e in section["refs"]:
        key = (e["file"], e["target_name"], e["in_symbol"])
        if key in expected:
            raise SystemExit(f"{lang}: duplicate manifest key {key}")
        expected[key] = e

    missing = sorted(set(expected) - set(actual), key=repr)
    extra = sorted(set(actual) - set(expected), key=repr)
    count_mismatch = sorted(
        [
            (key, expected[key].get("count", 1), len(actual[key]))
            for key in set(expected) & set(actual)
            if len(actual[key]) != expected[key].get("count", 1)
        ],
        key=lambda item: repr(item[0]),
    )

    false_positives: list = []
    misses: list = []
    correct = 0
    n_resolvable = sum(
        e.get("count", 1) for e in section["refs"] if e["expected"] is not None
    )
    n_resolved = sum(
        1 for targets in actual.values() for target in targets if target is not None
    )
    for key, e in sorted(expected.items(), key=lambda kv: repr(kv[0])):
        exp = e["expected"]
        for act in actual.get(key, []):
            if exp is None:
                if act is not None:
                    false_positives.append({"ref": key, "resolved_to": act, "why": "must stay unresolved"})
            elif act is None:
                misses.append({"ref": key, "expected": exp, "pattern": e["pattern"]})
            elif act != exp:
                false_positives.append({"ref": key, "resolved_to": act, "why": f"wrong target, expected {exp}"})
            else:
                correct += 1

    precision = correct / n_resolved if n_resolved else 1.0
    recall = correct / n_resolvable if n_resolvable else 1.0
    gate = (
        not missing
        and not extra
        and not count_mismatch
        and precision == PRECISION_GATE
        and n_resolvable >= MIN_RESOLVABLE
    )
    result = {
        "language": lang,
        "files": report.indexed,
        "refs_total": sum(len(v) for v in actual.values()),
        "refs_resolvable": n_resolvable,
        "refs_resolved": n_resolved,
        "correct": correct,
        "precision": precision,
        "recall": recall,
        "precision_gate": PRECISION_GATE,
        "recall_gate": RECALL_GATE,
        "false_positives": false_positives,
        "misses": misses,
        "manifest_missing_from_corpus": [list(k) for k in missing],
        "corpus_refs_missing_from_manifest": [list(k) for k in extra],
        "count_mismatches": [
            {"ref": list(k), "expected": want, "actual": got}
            for k, want, got in count_mismatch
        ],
        "gate_pass": gate,
    }
    if dump:
        result["actual_refs"] = [
            {"key": list(k), "targets": v}
            for k, v in sorted(actual.items(), key=lambda kv: repr(kv[0]))
        ]
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="print a JSON summary")
    ap.add_argument("--dump", action="store_true", help="include every stored ref group")
    args = ap.parse_args()

    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    results = []
    with tempfile.TemporaryDirectory(prefix="zhao-go-resolution-") as td:
        tmp = Path(td)
        for lang in manifest:
            results.append(_evaluate(lang, manifest[lang], tmp, dump=args.dump))

    if args.json:
        print(json.dumps({"results": results, "gate_pass": all(r["gate_pass"] for r in results)}, indent=2))
    else:
        for r in results:
            print(f"== {r['language']} ==")
            print(
                f"  files={r['files']} refs={r['refs_total']} "
                f"resolvable={r['refs_resolvable']} resolved={r['refs_resolved']} correct={r['correct']}"
            )
            print(f"  precision = {r['precision']:.4f} (gate: {r['precision_gate']:.4f})")
            print(f"  recall    = {r['recall']:.4f} (reported, NOT gated)")
            for fp in r["false_positives"]:
                print(f"  FALSE POSITIVE: {fp['ref']} -> {fp['resolved_to']} ({fp['why']})")
            for m in r["misses"]:
                print(f"  MISS: {m['ref']} expected {m['expected']} [{m['pattern']}]")
            for k in r["manifest_missing_from_corpus"]:
                print(f"  MANIFEST ENTRY WITHOUT CORPUS REF: {k}")
            for k in r["corpus_refs_missing_from_manifest"]:
                print(f"  CORPUS REF WITHOUT MANIFEST ENTRY: {k}")
            for m in r["count_mismatches"]:
                print(
                    f"  COUNT MISMATCH: {m['ref']} "
                    f"expected {m['expected']} got {m['actual']}"
                )
            print(f"  gate: {'PASS' if r['gate_pass'] else 'FAIL'}")
        ok = all(r["gate_pass"] for r in results)
        print(f"RESOLUTION GATE: {'PASS' if ok else 'FAIL'}")
    return 0 if all(r["gate_pass"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
