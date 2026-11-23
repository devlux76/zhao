#!/usr/bin/env python
"""M1 resolution recall gate — docs/specs/m1.3.md §3, docs/evaluation.md M1 row.

Indexes the curated fixture corpus (hermetic tmp copies + tmp stores), compares
EVERY stored ref against the hand-listed ground truth in manifest.json, and
reports:

  precision = correct resolutions / all resolutions   (gate: 100%)
  recall    = correct resolutions / resolvable refs   (gate: >=95% Python,
                                                       >=90% TypeScript)

A resolution is correct iff it lands on EXACTLY the manifest's target
(file + name_path). Resolving a must-stay-unresolved ref, or resolving to the
wrong symbol, is a false positive. Coverage is enforced both ways: every
manifest entry must match exactly one stored ref and vice versa (keys are
(file, target_name, in_symbol), unique by corpus construction).

Usage:
  uv run python eval/m1_resolution/run.py          # human report
  uv run python eval/m1_resolution/run.py --json   # machine-readable summary

Exit code 0 iff the gate passes; 1 otherwise.
"""

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from glyphon.graph import _rows, init_schema, open_graph
from glyphon.indexer import index_repo

HERE = Path(__file__).resolve().parent
RECALL_GATE = {"python": 0.95, "typescript": 0.90}
MIN_RESOLVABLE = {"python": 40, "typescript": 20}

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


def _evaluate(lang: str, section: dict, tmp: Path) -> dict:
    work = tmp / lang
    shutil.copytree(HERE / section["root"], work / "repo")
    rows, report = _collect(work / "repo", work / "store")

    actual: dict = {}
    for f, tn, _sb, enc, tf, tnp in rows:
        key = (f, tn, enc)
        if key in actual:
            raise SystemExit(f"{lang}: duplicate ref key {key} — manifest needs byte offsets")
        actual[key] = None if tf is None else {"file": tf, "name_path": tnp}

    expected: dict = {}
    for e in section["refs"]:
        key = (e["file"], e["target_name"], e["in_symbol"])
        if key in expected:
            raise SystemExit(f"{lang}: duplicate manifest key {key}")
        expected[key] = e

    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))

    false_positives: list = []
    misses: list = []
    correct = 0
    n_resolvable = sum(1 for e in section["refs"] if e["expected"] is not None)
    n_resolved = sum(1 for v in actual.values() if v is not None)
    for key, e in sorted(expected.items()):
        act = actual.get(key)
        exp = e["expected"]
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
        and precision == 1.0
        and recall >= RECALL_GATE[lang]
        and n_resolvable >= MIN_RESOLVABLE[lang]
    )
    return {
        "language": lang,
        "files": report.indexed,
        "refs_total": len(actual),
        "refs_resolvable": n_resolvable,
        "refs_resolved": n_resolved,
        "correct": correct,
        "precision": precision,
        "recall": recall,
        "recall_gate": RECALL_GATE[lang],
        "false_positives": false_positives,
        "misses": misses,
        "manifest_missing_from_corpus": [list(k) for k in missing],
        "corpus_refs_missing_from_manifest": [list(k) for k in extra],
        "gate_pass": gate,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="print a JSON summary")
    args = ap.parse_args()

    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    results = []
    with tempfile.TemporaryDirectory(prefix="glyphon-m1-resolution-") as td:
        tmp = Path(td)
        for lang in ("python", "typescript"):
            results.append(_evaluate(lang, manifest[lang], tmp))

    if args.json:
        print(json.dumps({"results": results, "gate_pass": all(r["gate_pass"] for r in results)}, indent=2))
    else:
        for r in results:
            print(f"== {r['language']} ==")
            print(
                f"  files={r['files']} refs={r['refs_total']} "
                f"resolvable={r['refs_resolvable']} resolved={r['refs_resolved']} correct={r['correct']}"
            )
            print(f"  precision = {r['precision']:.4f} (gate: 1.0000)")
            print(f"  recall    = {r['recall']:.4f} (gate: >= {r['recall_gate']:.2f})")
            for fp in r["false_positives"]:
                print(f"  FALSE POSITIVE: {fp['ref']} -> {fp['resolved_to']} ({fp['why']})")
            for m in r["misses"]:
                print(f"  MISS: {m['ref']} expected {m['expected']} [{m['pattern']}]")
            for k in r["manifest_missing_from_corpus"]:
                print(f"  MANIFEST ENTRY WITHOUT CORPUS REF: {k}")
            for k in r["corpus_refs_missing_from_manifest"]:
                print(f"  CORPUS REF WITHOUT MANIFEST ENTRY: {k}")
            print(f"  gate: {'PASS' if r['gate_pass'] else 'FAIL'}")
        ok = all(r["gate_pass"] for r in results)
        print(f"RESOLUTION GATE: {'PASS' if ok else 'FAIL'}")
    return 0 if all(r["gate_pass"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())