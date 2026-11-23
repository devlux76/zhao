#!/usr/bin/env python
"""B5 synthetic repo generator — docs/specs/m1.3.md §2.

Deterministic (seeded) synthetic Python repos: N files x 10 functions each,
with call chains + diamonds for impact queries and cross-file from-import
chains for resolution:

  - fn_k_0 calls fn_k_1 and fn_k_2          (diamond top)
  - fn_k_1 / fn_k_2 both call fn_k_3        (diamond merge)
  - fn_k_3 -> fn_k_4 -> ... -> fn_k_9       (in-file chain)
  - fn_k_9 calls fn_{k-1}_0 via from-import (cross-file chain, k > 0)

Files live in pkg_<k//100>/mod_<k>.py (100 files per package dir). Every ref
is statically resolvable under m1.md §3.5 (unique module-level defs, no
rebindings), so the bench measures the resolved-graph shape, not uncertainty.

Usage:
  uv run python eval/b5/gen_repo.py --size 10k --seed 20261123 --out DIR
  (--size accepts tiny|1k|10k or an explicit file count)
"""

import argparse
import random
from pathlib import Path

SIZES = {"tiny": 20, "1k": 1000, "10k": 10000}
FUNCS_PER_FILE = 10


def module_text(k: int, const: int) -> str:
    lines: list[str] = []
    if k > 0:
        pk = k - 1
        lines.append(f"from pkg_{pk // 100:03d}.mod_{pk:05d} import fn_{pk}_0")
    for j in range(FUNCS_PER_FILE):
        if j == 0:
            body = f"return fn_{k}_1(x) + fn_{k}_2(x) + {const}"
        elif j in (1, 2):
            body = f"return fn_{k}_3(x) + {const + j}"
        elif j < FUNCS_PER_FILE - 1:
            body = f"return fn_{k}_{j + 1}(x) + {const + j}"
        elif k > 0:
            body = f"return fn_{k - 1}_0(x) + {const + j}"
        else:
            body = f"return x + {const + j}"
        lines.append(f"def fn_{k}_{j}(x):")
        lines.append(f"    {body}")
        lines.append("")
    return "\n".join(lines) + "\n"


def expected_counts(n_files: int) -> dict:
    # file 0 has no cross-file call: 10 refs; every other file has 11
    return {
        "files": n_files,
        "symbols": FUNCS_PER_FILE * n_files,
        "refs": 11 * n_files - 1 if n_files else 0,
    }


def generate(root: Path, n_files: int, seed: int) -> dict:
    """Write the synthetic repo; returns metadata (counts + seed)."""
    rng = random.Random(seed)
    consts = [rng.randrange(1000) for _ in range(n_files)]
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for k in range(n_files):
        d = root / f"pkg_{k // 100:03d}"
        d.mkdir(exist_ok=True)
        (d / f"mod_{k:05d}.py").write_text(module_text(k, consts[k]), encoding="utf-8")
    meta = {"n_files": n_files, "seed": seed, **expected_counts(n_files)}
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--size", default="1k", help="tiny|1k|10k or an explicit file count")
    ap.add_argument("--seed", type=int, default=20261123)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()
    n = SIZES.get(args.size)
    if n is None:
        n = int(args.size)
    meta = generate(args.out, n, args.seed)
    print(f"generated {meta['files']} files ({meta['symbols']} symbols, {meta['refs']} refs) "
          f"seed={meta['seed']} at {args.out}")


if __name__ == "__main__":
    main()