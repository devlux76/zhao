"""M2.3 dogfood runner — setup / score / selftest (m2-tests.md §6).

setup: git-clone the repo into a fresh tmp run dir (NEVER mutates the source
repo), apply any seeded defects to the CLONE, snapshot baseline bytes.
score: deterministic scoring of the agent's JSONL call log against the
clone's final bytes, via the INDEPENDENT tree-sitter oracle (oracle.py —
no glyphon imports; B0 runner style). Gates: <1% apply failure, 0 fidelity
violations, 0 wrong-targets, navigation used on every completed
navigation-gated task. Writes results.md.
selftest: synthetic fixture repos + call logs exercising every verdict.

Hermetic: clones/logs/state live under tmp (or --runs-dir); no network.
Guards: client and runner refuse the live worktree (HARNESS_ROOT) and any
path inside it; the clone must differ from the repo root passed to setup.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import oracle
from checks import eval_check
from render import render_results

HERE = Path(__file__).resolve().parent
HARNESS_ROOT = HERE.parents[1]
DEFAULT_TASKS = HERE / "tasks.json"
DEFAULT_RESULTS = HERE / "results.md"

NAV_TOOLS = {"where", "uses", "impact", "search"}
READ_TOOLS = NAV_TOOLS | {"outline", "inspect", "diagnostics", "status"}
SURFACE = {
    "activate_repo", "status", "outline", "inspect", "where", "uses",
    "impact", "search", "diagnostics", "replace_body", "undo", "reindex",
    "insert_adjacent", "delete", "text_edit", "apply_batch", "rename",
}
# Tools whose apply=true call mutates file bytes (apply-failure gate + replay).
WRITE_TOOLS = {
    "replace_body", "insert_adjacent", "delete", "text_edit", "apply_batch", "rename",
}
_SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}


class GuardError(RuntimeError):
    """Refusal to operate on the live worktree / source repo."""


def load_tasks(path: Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["tasks"]


def load_calls(path: Path) -> list[dict]:
    calls = []
    for i, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            calls.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{i}: malformed JSONL record: {exc}") from exc
    return calls


def guard_clone(clone: Path, repo_root: Path | None = None) -> Path:
    """The clone must be a real dir OUTSIDE the live worktree (and outside
    the source repo when known). Never operate on the harness checkout."""
    clone = Path(clone).resolve()
    if not clone.is_dir():
        raise GuardError(f"clone path is not a directory: {clone}")
    if clone == HARNESS_ROOT or clone.is_relative_to(HARNESS_ROOT):
        raise GuardError(f"refusing to operate on the live worktree: {clone}")
    if repo_root is not None:
        repo_root = Path(repo_root).resolve()
        if clone == repo_root or clone.is_relative_to(repo_root):
            raise GuardError(f"clone must differ from the source repo: {clone}")
    return clone


def walk_files(root: Path) -> dict[str, bytes]:
    """rel posix path -> bytes for every file under root (skip artifacts)."""
    out: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        out[rel.as_posix()] = p.read_bytes()
    return out


# ------------------------------------------------------------------- setup


def _prewarm(clone: Path, state_dir: Path) -> None:
    """Workaround for an engine defect DISCOVERED by this harness: the bulk
    cold-index COPY path rejects newline-bearing attribute target_names
    (journal.py's multiline ``.execute(...).fetchone()`` chains and
    tests/m1/test_b4_fuzz.py), so activate_repo on a full clone of THIS repo
    raises mid-COPY. Setup therefore seeds the store with a 1-file bulk load
    (state.py — probed clean) and then runs the normal per-file incremental
    path over the whole repo. The agent's activate_repo is then a warm
    reindex THROUGH MCP; all agent writes stay on the MCP surface. This is
    setup plumbing only — scoring never imports the engine. Disable with
    --no-warm to reproduce the raw defect."""
    from glyphon import bulk
    from glyphon.indexer import index_repo
    from glyphon.read import activate_repo

    repo = activate_repo(clone, state_dir=state_dir)
    try:
        bulk.bulk_index(repo.graph, clone, ["src/glyphon/state.py"])
        index_repo(clone, repo.graph)
    finally:
        repo.graph.conn.close()
        repo.graph.db.close()


def cmd_setup(args) -> int:
    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        raise GuardError(f"--repo is not a git checkout: {repo}")
    runs_dir = Path(args.runs_dir).resolve() if args.runs_dir else Path(tempfile.gettempdir())
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="glyphon-dogfood-", dir=runs_dir))
    clone = run_dir / "clone"
    if clone == repo or clone.is_relative_to(repo):
        raise GuardError("clone destination must differ from the source repo")
    subprocess.run(
        ["git", "clone", "--no-hardlinks", "--quiet", str(repo), str(clone)],
        check=True, capture_output=True,
    )
    tasks = load_tasks(args.tasks)
    for t in tasks:
        seed = t.get("seed")
        if seed:
            p = clone / seed["file"]
            p.write_bytes(oracle.apply_seed(p.read_bytes(), seed["find"], seed["replace"]))
    # Same dir the client defaults to (<clone>/../dogfood-state), OUTSIDE the
    # clone tree. Pre-warmed AFTER seeding so the graph matches agent bytes.
    state_dir = run_dir / "dogfood-state"
    state_dir.mkdir()
    if not args.no_warm:
        _prewarm(clone, state_dir)
    # Baseline = post-seed bytes of every tracked file (the state the agent
    # starts from). Score replays logged writes from exactly these bytes.
    tracked = subprocess.run(
        ["git", "-C", str(clone), "ls-files", "-z"], check=True, capture_output=True
    ).stdout.decode("utf-8").split("\0")
    baseline_dir = run_dir / "baseline"
    for rel in tracked:
        if not rel:
            continue
        dst = baseline_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes((clone / rel).read_bytes())
    run = {
        "repo_root": str(repo), "clone": str(clone), "state_dir": str(state_dir),
        "baseline_dir": str(baseline_dir), "tasks": str(Path(args.tasks).resolve()),
        "warm": not args.no_warm,
    }
    (run_dir / "run.json").write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
    print(clone)
    return 0


# ------------------------------------------------------------------- score


def _replay_writes(
    calls: list[dict], baseline: dict[str, bytes], tasks: list[dict] | None = None
) -> tuple[dict, list[str]]:
    """Replay every successful logged write from the baseline bytes through
    the independent oracle (B0 replay_steps style, shifted-offset aware).

    M2: replace_body splices; undo pops the per-file stack.
    M3: insert_adjacent / delete / text_edit / apply_batch / rename are
    replayed through the additive helpers in oracle.py. Rename is multi-file
    (sites come from the logged payload) and records pre-images per batch_id
    so an ``undo {batch_id}`` restores all of its files.
    """
    state = dict(baseline)
    stacks: dict[str, list[bytes]] = {f: [b] for f, b in baseline.items()}
    batches: dict[str, dict[str, bytes]] = {}  # batch_id -> pre-image per file
    task_by_id = {t["id"]: t for t in (tasks or [])}
    problems: list[str] = []
    for idx, c in enumerate(calls):
        tool = c.get("tool")
        args = c.get("args") or {}
        pay = c.get("payload") if isinstance(c.get("payload"), dict) else {}  # reads return lists
        success = not c.get("is_error", False) and bool(pay.get("applied"))
        if tool in WRITE_TOOLS and args.get("apply") and success:
            f = args.get("path")
            task = task_by_id.get(c.get("task"), {})
            try:
                if tool == "rename":
                    sites = pay.get("sites") or []
                    old_np = task.get("target", {}).get("name_path", "")
                    old = old_np.rsplit("/", 1)[-1] or None
                    touched = {s["file"] for s in sites}
                    missing = sorted(touched - set(state))
                    if missing:
                        raise KeyError(f"site file(s) outside baseline: {missing}")
                    pre = {ff: state[ff] for ff in touched}
                    state.update(oracle.rename_sites(state, sites, args.get("new_name", ""), old))
                    bid = pay.get("batch_id")
                    if bid:
                        batches[bid] = pre
                    continue
                if f not in state:
                    problems.append(f"call {idx}: successful apply to file outside baseline: {f}")
                    continue
                if tool == "replace_body":
                    node = oracle.unique_body(state[f], args.get("name_path", ""))
                    out = oracle.splice(state[f], node.start_byte, node.end_byte,
                                        args.get("code", ""), args.get("indent", "    "))
                    if not oracle.i1_holds(state[f], node.start_byte, node.end_byte, out):
                        problems.append(f"call {idx}: replayed splice violates I1 on {f}")
                elif tool == "insert_adjacent":
                    out = oracle.insert_adjacent(
                        state[f], args.get("name_path", ""),
                        args.get("position", ""), args.get("code", ""),
                    )
                elif tool == "delete":
                    out = oracle.delete_definition(state[f], args.get("name_path", ""))
                elif tool == "text_edit":
                    out = oracle.text_edit(state[f], args.get("find", ""), args.get("replace", ""))
                elif tool == "apply_batch":
                    out = oracle.batch_ops(state[f], f, args.get("ops") or [])
                else:  # guarded by WRITE_TOOLS; keep explicit for reviewers
                    raise ValueError(f"unsupported write tool: {tool}")
            except (KeyError, ValueError) as exc:
                problems.append(f"call {idx}: logged apply not replayable: {exc}")
                continue
            state[f] = out
            stacks[f].append(out)
        elif tool == "undo" and args.get("apply") and not c.get("is_error", False) and pay.get("ok"):
            bid = args.get("batch_id")
            if bid:
                if bid in batches:
                    state.update(batches.pop(bid))
                else:
                    problems.append(f"call {idx}: successful batch undo with unknown batch_id {bid!r}")
                continue
            f = args.get("path")
            if f in stacks and len(stacks[f]) > 1:
                stacks[f].pop()
                state[f] = stacks[f][-1]
            else:
                problems.append(f"call {idx}: successful undo without replayable prior apply on {f}")
    return state, problems


def score_run(clone: Path, calls: list[dict], tasks: list[dict],
              baseline: dict[str, bytes]) -> dict:
    """Pure deterministic scoring of one dogfood run (m2-tests.md §6, §7).

    - apply-failure rate: write-tool apply=true attempts ending in isError or
      applied!=true, over all apply attempts (previews excluded). M2 counted
      replace_body; M3 counts all six mutating surface tools.
    - fidelity: replay every successful logged write from baseline through
      the independent oracle; final disk bytes must equal the replay (I1,
      shifted-offset aware, multi-file for rename). Added/deleted files and
      non-surface tools are fidelity violations.
    - wrong-target: a stamped successful apply aimed at another symbol/file,
      rename sites outside the task's allowed files, or final-byte changes to
      non-target symbols (B0 style, generalized to name_path scopes). Whole
      definition add/remove is allowed ONLY when the replay explains it
      (insert_adjacent / delete / rename legitimately change the def set).
    - navigation: completed navigation-gated tasks must have used at least
      one of where/uses/impact/search (recorded per task via the log's task
      stamp). Completion: every ground-truth check passes on final bytes.
    """
    clone = Path(clone)
    disk = walk_files(clone)
    task_by_id = {t["id"]: t for t in tasks}
    allowed: dict[str, set] = {}
    for t in tasks:
        allowed.setdefault(t["target"]["file"], set()).add(t["target"]["name_path"])
        # Cross-file tasks (rename) list every file they may legitimately touch.
        # The "*" marker skips body containment there: exact-byte replay is the
        # fidelity guarantee, and the per-call site check below is the target gate.
        for extra in t.get("files", []):
            allowed.setdefault(extra, set()).add("*")

    attempts = [c for c in calls
                if c.get("tool") in WRITE_TOOLS and (c.get("args") or {}).get("apply")]
    failures = [c for c in attempts
                if c.get("is_error") or not (c.get("payload") or {}).get("applied")]
    rate = len(failures) / len(attempts) if attempts else 0.0

    replayed, fidelity = _replay_writes(calls, baseline, tasks)
    added = sorted(set(disk) - set(baseline))
    deleted = sorted(set(baseline) - set(disk))
    changed = sorted(f for f in set(disk) & set(baseline) if disk[f] != baseline[f])
    fidelity += [f"file added (tasks never add files): {f}" for f in added]
    fidelity += [f"file deleted (tasks never delete files): {f}" for f in deleted]

    wrong: list[str] = []
    for f in changed:
        if replayed.get(f, baseline[f]) != disk[f]:
            fidelity.append(f"final bytes differ from logged-call replay: {f}")
        if f not in allowed:
            wrong.append(f"changed file has no task target: {f}")
            continue
        if "*" in allowed[f]:
            continue  # cross-file task file: exact replay + site check are the gates
        body_changed, defs_changed = oracle.changed_bodies(baseline[f], disk[f])
        # insert_adjacent/delete/rename legitimately change the definition set.
        # Only an UNEXPLAINED def change (not present in the replay) is a
        # wrong target; the replay itself is driven by stamped logged applies.
        expected_defs = (
            oracle.def_keys(baseline[f])
            != oracle.def_keys(replayed.get(f, baseline[f]))
        )
        if defs_changed:
            if not expected_defs:
                wrong.append(f"unexplained definitions added/removed in {f}")
            continue
        # Containment: a body edit at name_path P necessarily changes the
        # byte ranges of P's ancestors (enclosing scopes, e.g. the class of
        # an edited method) and descendants (nested defs inside the body).
        # Those are expected consequences, not wrong targets; only
        # UNRELATED symbols (e.g. sibling methods) are violations.
        targets = allowed[f]
        outside = sorted(
            np for np in body_changed
            if not any(np == t or np.startswith(t + "/") or t.startswith(np + "/")
                       for t in targets)
        )
        if outside:
            wrong.append(f"non-target symbol(s) edited in {f}: {', '.join(outside)}")
        if not body_changed:
            fidelity.append(f"file changed but no symbol body changed: {f}")

    def _attribution(tool: str, args: dict, payload: dict, t: dict) -> str | None:
        """Tool-specific exact-target check for one successful stamped apply."""
        tf, tnp = t["target"]["file"], t["target"]["name_path"]
        files = {tf} | set(t.get("files", []))
        if tool in ("replace_body", "insert_adjacent", "delete"):
            if (args.get("path"), args.get("name_path")) != (tf, tnp):
                return (f"applied to {args.get('path')}:{args.get('name_path')} "
                        f"instead of {tf}:{tnp}")
        elif tool == "text_edit":
            if args.get("path") != tf:
                return f"text_edit on {args.get('path')} instead of {tf}"
            find = args.get("find", "")
            try:
                body = oracle.body_bytes(baseline.get(tf, b""), tnp)
            except KeyError:
                body = b""
            if find and find.encode("utf-8") not in body:
                return f"text_edit find outside target body {tnp}"
        elif tool == "apply_batch":
            if args.get("path") != tf:
                return f"batch on {args.get('path')} instead of {tf}"
            for op in args.get("ops") or []:
                op_np = op.get("name_path")
                if op_np is not None and op_np != tnp:
                    return f"batch op targeted {op_np} instead of {tnp}"
        elif tool == "rename":
            if (args.get("path"), args.get("name_path")) != (tf, tnp):
                return (f"renamed {args.get('path')}:{args.get('name_path')} "
                        f"instead of {tf}:{tnp}")
            for site in payload.get("sites") or []:
                if site.get("file") not in files:
                    return f"rename site in untargeted file {site.get('file')}"
        return None

    task_wrong = {t["id"]: False for t in tasks}
    for idx, c in enumerate(calls):
        tool = c.get("tool")
        args = c.get("args") or {}
        if (tool not in WRITE_TOOLS or not args.get("apply")
                or c.get("is_error") or not (c.get("payload") or {}).get("applied")):
            continue
        t = task_by_id.get(c.get("task"))
        if t is None:
            # Attribution is mandatory: an unstamped/unknown-stamped apply
            # bypasses the exact-target check and, with the ancestor
            # exclusion, could hide a wrong target (exit-review complaint 1).
            wrong.append(f"call {idx}: successful apply with missing/unknown "
                         f"task stamp {c.get('task')!r}")
            continue
        complaint = _attribution(tool, args, c.get("payload") or {}, t)
        if complaint:
            task_wrong[t["id"]] = True
            wrong.append(f"call {idx}: task {t['id']} {complaint}")

    unknown_tools = sorted({str(c.get("tool")) for c in calls if c.get("tool") not in SURFACE})
    if unknown_tools:
        fidelity.append(f"non-surface tool(s) in log: {', '.join(unknown_tools)}")

    task_rows = []
    nav_missing = []
    for t in tasks:
        tcalls = [c for c in calls if c.get("task") == t["id"]]
        nav = sorted({c["tool"] for c in tcalls if c.get("tool") in NAV_TOOLS})
        reads = sorted({c["tool"] for c in tcalls if c.get("tool") in READ_TOOLS})
        n_apply = sum(1 for c in tcalls
                      if c.get("tool") in WRITE_TOOLS and (c.get("args") or {}).get("apply"))
        checks = []
        for chk in t["checks"]:
            okc, note = eval_check(chk, disk, baseline)
            checks.append({"kind": chk["kind"], "ok": okc, "note": note})
        completed = all(c["ok"] for c in checks)
        if t.get("navigation") and completed and not nav:
            nav_missing.append(t["id"])
        task_rows.append({
            "id": t["id"], "category": t["category"],
            "target": f"{t['target']['file']}:{t['target']['name_path']}",
            "navigation_required": bool(t.get("navigation")),
            "nav_tools": nav, "read_tools": reads, "apply_attempts": n_apply,
            "completed": completed, "wrong_target": task_wrong[t["id"]],
            "checks": checks,
        })

    gates = {
        "apply_failure": rate < 0.01,
        "fidelity": not fidelity,
        "wrong_target": not wrong,
        "navigation": not nav_missing,
    }
    tool_counts: dict[str, int] = {}
    for c in calls:
        tool_counts[str(c.get("tool"))] = tool_counts.get(str(c.get("tool")), 0) + 1
    completed_n = sum(1 for r in task_rows if r["completed"])
    return {
        "clone": str(clone), "calls": len(calls),
        "apply": {"attempts": len(attempts), "failures": len(failures), "rate": rate},
        "gates": gates, "passed": all(gates.values()),
        "fidelity_violations": fidelity, "wrong_target_violations": wrong,
        "navigation_missing": nav_missing,
        "tasks": task_rows, "completed": completed_n, "total": len(tasks),
        "tool_counts": dict(sorted(tool_counts.items())),
    }


def cmd_score(args) -> int:
    clone = guard_clone(Path(args.clone))
    run_path = clone.parent / "run.json"
    if not run_path.is_file():
        raise GuardError(f"no run.json next to clone (run setup first): {run_path}")
    run = json.loads(run_path.read_text(encoding="utf-8"))
    if Path(run["clone"]).resolve() != clone:
        raise GuardError("run.json clone path does not match --clone")
    guard_clone(clone, repo_root=Path(run["repo_root"]))
    tasks = load_tasks(args.tasks or run["tasks"])
    calls = load_calls(args.log)
    baseline = walk_files(Path(run["baseline_dir"]))
    report = score_run(clone, calls, tasks, baseline)
    results = Path(args.results) if args.results else DEFAULT_RESULTS
    results.parent.mkdir(parents=True, exist_ok=True)
    results.write_text(render_results(report, run), encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("gates", "apply", "completed", "total", "passed")},
                     indent=2))
    print(f"results: {results}")
    return 0 if report["passed"] else 1


# --------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M2.3 dogfood runner (m2-tests.md §6)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_setup = sub.add_parser("setup", help="clone the repo into a fresh tmp run dir")
    p_setup.add_argument("--repo", required=True, help="source repo (never mutated)")
    p_setup.add_argument("--runs-dir", help="parent for run dirs (default: system tmp)")
    p_setup.add_argument("--tasks", default=str(DEFAULT_TASKS))
    p_setup.add_argument("--no-warm", action="store_true",
                         help="skip the state pre-warm (reproduces the bulk-COPY defect)")
    p_score = sub.add_parser("score", help="score a run; writes results.md")
    p_score.add_argument("--clone", required=True)
    p_score.add_argument("--log", required=True, help="JSONL call log from mcp_client.py")
    p_score.add_argument("--results", help=f"output path (default {DEFAULT_RESULTS})")
    p_score.add_argument("--tasks", help="override tasks.json (default: run.json's)")
    sub.add_parser("selftest", help="synthetic scorer fixtures (red/green evidence)")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "setup":
            return cmd_setup(args)
        if args.cmd == "score":
            return cmd_score(args)
        from selftest import selftest as run_selftest
        ok, lines = run_selftest(score_run)
        print("\n".join(lines))
        return 0 if ok else 1
    except GuardError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())