"""Shared helpers + corpus constants for the M3.2 write-ops tests
(split from test_write_ops.py for the repository's <=500-line rule; test
bodies unchanged).

Pure: imports NO glyphon.write code, so this module stays importable while
the ops are absent (red-first collection errors live in the test modules).
Corpus ground truth (probed via the oracle): arith.py add (0,31,19,31),
sub (33,64,52,64); uses(add) == [caller.py/use_add]; uses(sub) == [];
"return a" occurs at [19, 52].
"""

import hashlib

from glyphon.read import outline
from m1.conftest import live_definitions

MUL_CODE = "def mul(a, b):\n    return a * b\n"

# A clean 3-op batch: op2's find exists ONLY after op1 (cumulative proof);
# op2 lengthens the file by 4 bytes so op3 must resolve `sub` at its SHIFTED
# range (I1 inside a batch).
BATCH_OPS = [
    {"op": "replace_body", "name_path": "add", "code": "return a * b"},
    {"op": "text_edit", "find": "return a * b", "replace": "return a * b * 1"},
    {"op": "insert_adjacent", "name_path": "sub", "position": "after", "code": MUL_CODE},
]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _oracle_ranges(source: bytes) -> dict:
    return {np: ranges[0] for np, ranges in live_definitions(source).items()}


def _outline_ranges(r, path: str) -> dict:
    return {
        s["name_path"]: (s["start_byte"], s["end_byte"], s["body_start"], s["body_end"])
        for s in outline(r, path)
    }


def _occurrences(source: bytes, find: bytes) -> list[int]:
    """Independent scan: every byte offset where find occurs, ascending."""
    out, i = [], source.find(find)
    while i != -1:
        out.append(i)
        i = source.find(find, i + 1)
    return out


def _def_bytes(source: bytes, name_path: str) -> bytes:
    s, e, _bs, _be = live_definitions(source)[name_path][0]
    return source[s:e]
