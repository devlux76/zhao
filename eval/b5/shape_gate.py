#!/usr/bin/env python
"""M1.4 shape-identity gate — docs/specs/m1.4.md §2.1.

The bulk-produced (COPY cold path) graph must EQUAL the per-file-produced
(transactional M1.1 path) graph of the same repo: all 8 node/edge counts,
the FULL USES tuple set, and where/uses/impact results on sampled names.
Reuses eval/b5/query_scaling.py's verify machinery verbatim.

Usage:
  uv run python eval/b5/shape_gate.py                 # 1k, seed 20261123
  uv run python eval/b5/shape_gate.py --workdir DIR   # keep stores for inspection
"""

import argparse
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_repo import SIZES, generate  # noqa: E402
from query_scaling import _pin_single_core, verify  # noqa: E402

from glyphon.graph import init_schema, open_graph  # noqa: E402
from glyphon.indexer import _index_per_file, _walk_stats, index_repo  # noqa: E402

DEFAULT_SEED = 20261123


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--size", default="1k")
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--workdir", type=Path, default=None)
    args = ap.parse_args()
    n = SIZES.get(args.size) or int(args.size)
    _pin_single_core()

    with tempfile.TemporaryDirectory(prefix="glyphon-m14-shape-") as td:
        workdir = args.workdir or Path(td)
        workdir.mkdir(parents=True, exist_ok=True)
        repo = workdir / "repo"
        generate(repo, n, args.seed)

        # bulk cold path (index_repo on an EMPTY graph)
        gb = open_graph(workdir / "bulk-store")
        init_schema(gb)
        gb.conn.execute("CALL threads=1")
        t0 = time.perf_counter()
        rb = index_repo(repo, gb)
        bulk_s = time.perf_counter() - t0
        print(
            f"bulk: {bulk_s:.2f}s ({n / bulk_s:.1f} files/s) "
            f"indexed={rb.indexed} symbols={rb.symbols} refs={rb.refs} "
            f"unresolved={rb.unresolved}",
            flush=True,
        )

        # per-file transactional path on an empty graph (same code index_repo
        # uses for non-empty graphs)
        gi = open_graph(workdir / "perfile" / "store-cold")
        init_schema(gi)
        gi.conn.execute("CALL threads=1")
        t0 = time.perf_counter()
        ri = _index_per_file(repo, gi, _walk_stats(repo), {})
        perfile_s = time.perf_counter() - t0
        print(
            f"per-file: {perfile_s:.2f}s ({n / perfile_s:.1f} files/s) "
            f"indexed={ri.indexed} symbols={ri.symbols} refs={ri.refs} "
            f"unresolved={ri.unresolved}",
            flush=True,
        )

        if rb.unresolved != 0 or ri.unresolved != 0:
            print("SHAPE IDENTITY FAIL: synthetic refs must all resolve")
            return 1
        ok = verify(workdir / "bulk-store", workdir / "perfile", n, args.seed)
        print(f"SHAPE IDENTITY {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())