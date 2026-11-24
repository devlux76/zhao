"""B2 static token-win measurement (m3.md §5.1).

No agent, no network, no model tokenizer: each task is a real function in this
repository at the current checkout. Two equivalent *instructions* are built
for the same target bytes:

  * structural: tool + path + name_path + full replacement body (apply:false)
  * line/diff:  tool + path + exact line range + one unified-diff hunk

Both instructions are executed against the same original file bytes: the
structural body through the independent dogfood oracle's ``splice``, the
hunk through a small deterministic single-hunk applier. They MUST produce the
same bytes or the task aborts (no silent approximation).

Size is reported in characters, UTF-8 bytes and the chars/4 token estimate,
per task and in aggregate. The addressing-only comparison drops the body and
hunk so only the target description is compared. The win is REPORTED, never
gated: this script exits 0 whenever all equivalence checks hold.

Run: uv run python eval/b2/measure.py   (rewrites eval/b2/results.md)
"""

from __future__ import annotations

import difflib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "eval" / "dogfood"))

import oracle  # noqa: E402  (path set up above; dogfood is the byte oracle)

RESULTS = HERE / "results.md"
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

# (id, file, name_path, unique find inside the definition, one-line replacement)
# Every find/replace is a real, behavior-preserving edit of a function in this
# checkout. No fabricated code and no fixtures copied from a model transcript.
TASKS = [
    ("b2-01", "src/glyphon/indexer.py", "_has_pack_suffix",
     "return 0 < i < len(base) - 1 and base[i:].lower() in exts",
     "return (0 < i < len(base) - 1) and base[i:].lower() in exts"),
    ("b2-02", "src/glyphon/graph.py", "symbol_id",
     "digest[:8]", "digest[0:8]"),
    ("b2-03", "src/glyphon/graph.py", "ref_id",
     "digest[:8]", "digest[0:8]"),
    ("b2-04", "src/glyphon/graph.py", "enclosing_for",
     "if ref.in_symbol is None:", "if not ref.in_symbol:"),
    ("b2-05", "src/glyphon/state.py", "default_state_dir",
     "p.mkdir(parents=True, exist_ok=True)",
     "p.mkdir(parents=True, exist_ok=True, mode=0o700)"),
    ("b2-06", "src/glyphon/state.py", "repo_store_dir",
     "hexdigest()[:16]", "hexdigest()[0:16]"),
    ("b2-07", "src/glyphon/packs/__init__.py", "canonical_target",
     'return " ".join(text.split())', 'return " ".join(text.split()).strip()'),
    ("b2-08", "src/glyphon/packs/__init__.py", "remember_source",
     "_SOURCE_CACHE.move_to_end(digest)",
     "_SOURCE_CACHE.move_to_end(digest, last=True)"),
    ("b2-09", "src/glyphon/packs/__init__.py", "cached_source",
     "_SOURCE_CACHE.move_to_end(digest)",
     "_SOURCE_CACHE.move_to_end(digest, last=True)"),
    ("b2-10", "src/glyphon/packs/__init__.py", "pack_for_path",
     "Path(path).suffix.lower()", "Path(path).suffix.casefold()"),
]


def compact(obj: dict) -> str:
    """Canonical compact JSON: byte-for-byte reproducible instruction text."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def size(text: str) -> tuple[int, int, int]:
    """(chars, utf-8 bytes, ceil(chars/4) token estimate)."""
    chars = len(text)
    return chars, len(text.encode("utf-8")), -(-chars // 4)


def one_hunk(old: str, new: str, path: str) -> str:
    """The single unified hunk turning ``old`` into ``new`` (3 lines context)."""
    lines = list(difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True),
        fromfile=path, tofile=path, n=3, lineterm="",
    ))
    hunks = [ln for ln in lines if ln.startswith("@@")]
    if len(hunks) != 1:
        raise ValueError(f"{path}: expected one hunk, got {len(hunks)}")
    out: list[str] = []
    for ln in lines:
        if ln.startswith("---") or ln.startswith("+++"):
            continue
        if ln.startswith("@@"):
            out.append(ln + "\n")  # control line: lineterm="" omitted it
        else:
            out.append(ln)  # body lines keep their exact source terminator
    return "".join(out)


def apply_hunk(source: str, hunk: str) -> str:
    """Apply one unified hunk, using only its old line count (no fuzzy match)."""
    head, *body = hunk.splitlines(keepends=True)
    m = HUNK_HEADER.match(head.rstrip("\n"))
    if not m:
        raise ValueError(f"bad hunk header: {head!r}")
    old_start = int(m.group(1))
    old_count = int(m.group(2) or "1")
    new: list[str] = []
    seen_old = 0
    for ln in body:
        if ln.startswith("\\"):
            continue
        marker, text = ln[0], ln[1:]
        # Body lines came from splitlines(keepends=True): keep their exact
        # terminator (some files do not end with a newline).
        if marker == "-":
            seen_old += 1
        elif marker == "+":
            new.append(text)
        elif marker == " ":
            seen_old += 1
            new.append(text)
        else:
            raise ValueError(f"bad hunk line: {ln!r}")
    if seen_old != old_count:
        raise ValueError(f"hunk old count {old_count} != body {seen_old}")
    lines = source.splitlines(keepends=True)
    start = old_start - 1
    if start < 0 or start + old_count > len(lines):
        raise ValueError(f"hunk range outside source: {old_start},{old_count}")
    return "".join(lines[:start] + new + lines[start + old_count:])


def measure_task(task: tuple[str, str, str, str, str]) -> dict:
    tid, rel, name_path, find, repl = task
    source_bytes = (ROOT / rel).read_bytes()
    source = source_bytes.decode("utf-8")
    node = oracle.unique_def(source_bytes, name_path)
    old_def = source_bytes[node.start_byte:node.end_byte].decode("utf-8")
    if old_def.count(find) != 1:
        raise ValueError(f"{tid}: find text not unique in {name_path}")
    new_def = old_def.replace(find, repl, 1)

    # Structural route: full replacement body through the byte oracle.
    expected = oracle.splice(source_bytes, node.start_byte, node.end_byte, new_def)
    structural = compact({
        "tool": "replace_body", "path": rel, "name_path": name_path,
        "body": new_def, "apply": False,
    })

    # Line/diff route: exact range + hunk applied to the same source bytes.
    start_line = source[:node.start_byte].count("\n") + 1
    end_line = start_line + old_def.count("\n") - 1
    hunk = one_hunk(source, expected.decode("utf-8"), rel)
    got = apply_hunk(source, hunk).encode("utf-8")
    if got != expected:
        raise ValueError(f"{tid}: structural and line/diff bytes differ")
    line_diff = compact({
        "tool": "apply_batch", "path": rel,
        "lines": f"{start_line}-{end_line}", "hunk": hunk,
    })

    # Addressing-only: drop body/hunk payloads from each instruction.
    structural_addr = compact({"tool": "replace_body", "path": rel,
                               "name_path": name_path})
    line_addr = compact({"tool": "apply_batch", "path": rel,
                         "lines": f"{start_line}-{end_line}"})

    sc, sb, st = size(structural)
    lc, lb, lt = size(line_diff)
    ac, _, _ = size(structural_addr)
    bc, _, _ = size(line_addr)
    return {
        "id": tid, "target": f"{rel}:{name_path}",
        "lines": f"{start_line}-{end_line}", "bytes_changed": len(expected),
        "equal_bytes": True,
        "s_chars": sc, "s_bytes": sb, "s_tokens": st,
        "l_chars": lc, "l_bytes": lb, "l_tokens": lt,
        "ratio": round(lc / sc, 3), "token_ratio": round(lt / st, 3),
        "addr_s": ac, "addr_l": bc, "addr_ratio": round(bc / ac, 3),
    }


def fmt_ratio(value: float) -> str:
    return f"{value:.3f} ({value:.1%})"


def render(rows: list[dict]) -> str:
    sums = {k: sum(r[k] for r in rows) for k in (
        "s_chars", "s_bytes", "s_tokens", "l_chars", "l_bytes", "l_tokens",
        "addr_s", "addr_l")}
    ratio = sums["l_chars"] / sums["s_chars"]
    tok_ratio = sums["l_tokens"] / sums["s_tokens"]
    addr_ratio = sums["addr_l"] / sums["addr_s"]
    winner = "line/diff" if ratio < 1 else "structural"
    out = [
        "# B2 — static token-win measurement",
        "",
        "Static and deterministic: no agent run, no network, no tokenizer "
        "dependency. The corpus is 10 real functions in this checkout. For "
        "each, two instructions describe the same byte change:",
        "",
        "- **structural**: `replace_body` with `path`, `name_path` and the full "
        "replacement body (`apply:false`).",
        "- **line/diff**: `apply_batch` with `path`, an exact `start-end` line "
        "range and one unified-diff hunk (3 context lines).",
        "",
        "The structural body is spliced with the independent dogfood oracle "
        "(same byte rules as production writes). The hunk is replayed by a "
        "single-hunk applier that trusts only the header's old line count. "
        "Both results are compared byte-for-byte and must match; no task is "
        "recorded otherwise. Sizes count the compact JSON instruction text: "
        "characters, UTF-8 bytes and the chars/4 token estimate. The "
        "addressing-only comparison drops the body/hunk payloads. This is a "
        "measurement, not a gate: the script exits 0 on equivalence, whatever "
        "the ratios say.",
        "",
        "## Per-task results",
        "",
        "| task | target | lines | struct chars | diff chars | char ratio | "
        "struct tok | diff tok | addr ratio | equal bytes |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in rows:
        out.append(
            f"| {r['id']} | `{r['target']}` | {r['lines']} | {r['s_chars']} | "
            f"{r['l_chars']} | {fmt_ratio(r['ratio'])} | {r['s_tokens']} | "
            f"{r['l_tokens']} | {fmt_ratio(r['addr_ratio'])} | yes |"
        )
    out += [
        "",
        "## Aggregate",
        "",
        f"- Structural instruction: **{sums['s_chars']} chars**, "
        f"{sums['s_bytes']} bytes, {sums['s_tokens']} estimated tokens.",
        f"- Line/diff instruction: **{sums['l_chars']} chars**, "
        f"{sums['l_bytes']} bytes, {sums['l_tokens']} estimated tokens.",
        f"- Char ratio (line/diff ÷ structural): **{fmt_ratio(ratio)}** — "
        f"{winner} path is shorter.",
        f"- Token-estimate ratio: **{fmt_ratio(tok_ratio)}**.",
        f"- Addressing-only ratio: **{fmt_ratio(addr_ratio)}** "
        f"({sums['addr_l']} vs {sums['addr_s']} chars).",
        f"- Equivalence: {len(rows)}/{len(rows)} tasks produced identical bytes; "
        "no approximations.",
        "",
        "## Interpretation",
        "",
        "A ratio below 1.0 means the line/diff instruction is cheaper to "
        "transmit; above 1.0 favours the structural form. The full-instruction "
        "ratio includes the edit payload itself (body vs hunk), while the "
        "addressing-only ratio isolates how expensively the target is named. "
        "Both are reported because a win in one does not imply a win in the "
        "other. No threshold is applied.",
        "",
    ]
    return "\n".join(out)


def main() -> int:
    rows = [measure_task(t) for t in TASKS]
    RESULTS.write_text(render(rows), encoding="utf-8")
    totals = {k: sum(r[k] for r in rows) for k in ("s_chars", "l_chars")}
    print(f"B2: {len(rows)} tasks, all byte-equivalent")
    print(f"structural chars={totals['s_chars']} line/diff chars={totals['l_chars']} "
          f"ratio={totals['l_chars'] / totals['s_chars']:.3f}")
    print(f"wrote {RESULTS.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
