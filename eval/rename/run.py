#!/usr/bin/env python
"""M3.3 rename gate — docs/specs/m3.md §3.3, m3-tests.md §3 (0-missed-callers).

Indexes each curated case (hermetic tmp copies + tmp stores), verifies the
hand-listed ground truth in manifest.json against the stored graph FIRST,
then drives preview_rename/apply_rename:

  clean      — strict preview/apply succeed; sites == manifest == whole-word
               oracle (when whole_word); post bytes == independent reverse-
               offset splice at EXACTLY the manifest sites (0 false edits);
               every pre-resolved caller resolves to the RENAMED symbol after
               the one reindex (0 missed callers); ONE batch_id + one journal
               pre-image per affected file.
  uncertain  — strict preview AND apply refuse scope_uncertain with a list
               covering the manifest uncertainty files, zero mutation; the
               non-strict apply lands the provable sites only, with warnings.
  collision  — preview AND apply refuse collision; zero mutation; no journal.

The expected post-images are computed by THIS runner's splice oracle, never
taken from the implementation; the whole-word scan is a second independent
site oracle for the clean cases.

Usage:
  uv run python eval/rename/run.py          # human report
  uv run python eval/rename/run.py --json   # machine-readable summary

Exit code 0 iff the gate passes; 1 otherwise.
"""

import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from glyphon.graph import _rows, init_schema, open_graph
from glyphon.indexer import index_repo
from glyphon.read import Repo
from glyphon.rename import apply_rename, preview_rename  # RED until M3.3 lands

HERE = Path(__file__).resolve().parent
MIN_CASES = 8  # guards against a vacuously-passing tiny corpus

_REF_QUERY = (
    "MATCH (r:Ref) "
    "OPTIONAL MATCH (r)-[:IN_SYMBOL]->(enc:Symbol) "
    "OPTIONAL MATCH (r)-[:USES]->(t:Symbol) "
    "RETURN r.file, r.target_name, r.start_byte, enc.name_path, t.file, t.name_path"
)


def _resolved_map(g) -> dict:
    out = {}
    for f, tn, sb, enc, tf, tnp in _rows(g, _REF_QUERY):
        if tf is not None:
            out[(f, tn, enc, sb)] = (tf, tnp)
    return out


def _whole_word(source: bytes, name: str) -> list:
    pat = re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(name.encode()) + rb"(?![A-Za-z0-9_])")
    return [(m.start(), m.end()) for m in pat.finditer(source)]


def _splice(source: bytes, sites: list, old: str, new: str) -> bytes:
    """Independent reverse-offset splice; each range must hold the old name."""
    out = source
    for s in sorted(sites, key=lambda s: s["start_byte"], reverse=True):
        sb, eb = s["start_byte"], s["end_byte"]
        if source[sb:eb] != old.encode():
            raise SystemExit(f"manifest site {s} does not hold {old!r}")
        out = out[:sb] + new.encode() + out[eb:]
    return out


def _journal_rows(work: Path) -> list:
    out = []
    for db in sorted(work.rglob("journal.db")):
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            out.extend(
                con.execute("SELECT batch_id, path FROM undo_entries ORDER BY id")
            )
        finally:
            con.close()
    return out


def _disk_sources(repo_root: Path) -> dict:
    return {
        p.relative_to(repo_root).as_posix(): p.read_bytes()
        for p in sorted(repo_root.rglob("*.py"))
    }


def _missed_and_stale(spec: dict, resolved: dict, new_np: str) -> tuple:
    """0-missed-callers gate: every hand-listed resolved caller must resolve
    to the RENAMED symbol post-reindex (file + in_symbol attribution), and no
    resolved ref may still target the old symbol. Works for aliased bindings
    too (the call text keeps the alias; the binding is what got renamed)."""
    missed = []
    for e in spec["resolved_callers"]:
        hit = any(
            f == e["file"] and enc == e["in_symbol"] and tgt == (spec["path"], new_np)
            for (f, _tn, enc, _sb), tgt in resolved.items()
        )
        if not hit:
            missed.append(e)
    stale = [
        list(k) for k, tgt in resolved.items() if tgt == (spec["path"], spec["name_path"])
    ]
    return missed, stale


def _evaluate(case: str, spec: dict, tmp: Path) -> dict:
    work = tmp / case
    shutil.copytree(HERE / spec["root"], work / "repo")
    g = open_graph(work / "store")
    init_schema(g)
    index_repo(work / "repo", g)
    repo = Repo(graph=g, root=work / "repo")
    sources = _disk_sources(work / "repo")
    old = spec["name_path"].rsplit("/", 1)[-1]
    new = spec["new_name"]
    new_np = (
        spec["name_path"].rsplit("/", 1)[0] + "/" + new
        if "/" in spec["name_path"]
        else new
    )
    affected = spec["affected_files"]
    expected_new = {
        f: _splice(sources[f], [s for s in spec["sites"] if s["file"] == f], old, new)
        for f in affected
    }

    # precondition: the corpus resolves EXACTLY as hand-listed (both ways)
    expected_resolved = {
        (e["file"], e["target_name"], e["in_symbol"], e["start_byte"]): (
            e["target_file"],
            e["target_name_path"],
        )
        for e in spec["resolved_callers"]
    }
    precondition_ok = _resolved_map(g) == expected_resolved

    res = {
        "case": case,
        "mode": spec["mode"],
        "precondition_ok": precondition_ok,
        "sites_match": None,
        "whole_word_match": None,
        "strict_refused": None,
        "applied": None,
        "missed_callers": 0,
        "false_edits": 0,
        "misses": [],
        "stale_old_refs": [],
        "false_edit_files": [],
        "journal_ok": False,
        "gate_pass": False,
    }
    args = dict(path=spec["path"], name_path=spec["name_path"], new_name=new)

    if spec["mode"] == "collision":
        p = preview_rename(repo, **args)
        a = apply_rename(repo, **args)
        res["applied"] = False
        res["strict_refused"] = (
            p.ok is False
            and p.error_code == "collision"
            and a.applied is False
            and a.error_code == "collision"
        )
        res["journal_ok"] = _journal_rows(work) == []
        ok = res["strict_refused"] and res["journal_ok"]
    else:
        if spec["mode"] == "uncertain":
            p_strict = preview_rename(repo, **args)
            a_strict = apply_rename(repo, **args)
            res["strict_refused"] = (
                p_strict.ok is False
                and p_strict.error_code == "scope_uncertain"
                and bool(p_strict.uncertainty)
                and a_strict.applied is False
                and a_strict.error_code == "scope_uncertain"
                and set(spec["uncertainty_files"])
                <= {u["file"] for u in p_strict.uncertainty}
            )
            untouched = _disk_sources(work / "repo") == sources
            res["journal_ok"] = untouched and _journal_rows(work) == []
            if not res["strict_refused"] or not res["journal_ok"]:
                res["gate_pass"] = False
                return res
            args["strict"] = False

        p = preview_rename(repo, **args)
        site_tuples = sorted(
            (s["file"], s["start_byte"], s["end_byte"]) for s in p.sites
        )
        manifest_tuples = sorted(
            (s["file"], s["start_byte"], s["end_byte"]) for s in spec["sites"]
        )
        res["sites_match"] = p.ok and site_tuples == manifest_tuples
        if spec["whole_word"]:
            ww = sorted(
                (f, sb, eb) for f in affected for sb, eb in _whole_word(sources[f], old)
            )
            res["whole_word_match"] = site_tuples == ww
        a = apply_rename(repo, **args)
        res["applied"] = a.applied
        if spec["mode"] == "uncertain":
            res["applied"] = a.applied and bool(a.warnings)

        # 0 false edits: disk == independent splice oracle, byte-exact, and
        # every unaffected file is untouched.
        post = _disk_sources(work / "repo")
        res["false_edit_files"] = sorted(
            f for f in sources if post.get(f) != expected_new.get(f, sources[f])
        )
        res["false_edits"] = len(res["false_edit_files"])
        # 0 missed callers: resolution-level gate after the ONE reindex
        res["misses"], res["stale_old_refs"] = _missed_and_stale(
            spec, _resolved_map(g), new_np
        )
        res["missed_callers"] = len(res["misses"]) + len(res["stale_old_refs"])
        rows = _journal_rows(work)
        res["journal_ok"] = (
            len(rows) == len(affected)
            and {r[1] for r in rows} == set(affected)
            and len({r[0] for r in rows}) == 1
            and bool(a.batch_id)
            and {r[0] for r in rows} == {a.batch_id}
        )
        ok = (
            res["sites_match"]
            and res["whole_word_match"] is not False
            and res["applied"]
            and res["missed_callers"] == 0
            and res["false_edits"] == 0
            and res["journal_ok"]
        )

    res["gate_pass"] = bool(precondition_ok and ok)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="print a JSON summary")
    args = ap.parse_args()

    manifest = json.loads((HERE / "manifest.json").read_text(encoding="utf-8"))
    corpus_cases = {p.name for p in (HERE / "corpus").iterdir() if p.is_dir()}
    coverage_ok = set(manifest) == corpus_cases and len(manifest) >= MIN_CASES
    results = []
    with tempfile.TemporaryDirectory(prefix="glyphon-rename-") as td:
        tmp = Path(td)
        for case in sorted(manifest):
            results.append(_evaluate(case, manifest[case], tmp))

    gate = coverage_ok and all(r["gate_pass"] for r in results)
    if args.json:
        print(json.dumps({"results": results, "gate_pass": gate}, indent=2))
    else:
        for r in results:
            print(f"== {r['case']} ({r['mode']}) ==")
            print(f"  precondition_ok={r['precondition_ok']} sites_match={r['sites_match']}")
            if r["whole_word_match"] is not None:
                print(f"  whole_word_match={r['whole_word_match']}")
            if r["strict_refused"] is not None:
                print(f"  strict_refused={r['strict_refused']}")
            if r["applied"] is not None:
                print(f"  applied={r['applied']}")
            print(f"  missed_callers={r['missed_callers']} false_edits={r['false_edits']}")
            for m in r["misses"]:
                print(f"  MISSED CALLER: {m}")
            for k in r["stale_old_refs"]:
                print(f"  STILL RESOLVES TO OLD SYMBOL: {k}")
            for f in r["false_edit_files"]:
                print(f"  FALSE EDIT (bytes differ from oracle): {f}")
            print(f"  journal_ok={r['journal_ok']}")
            print(f"  gate: {'PASS' if r['gate_pass'] else 'FAIL'}")
        if not coverage_ok:
            print("COVERAGE FAIL: manifest/corpus mismatch or too few cases")
        print(f"RENAME GATE: {'PASS' if gate else 'FAIL'}")
    return 0 if gate else 1


if __name__ == "__main__":
    sys.exit(main())
