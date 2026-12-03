"""Unified diff and changed-byte accounting for write previews (split out of
zhao.write for the 500-line rule; zhao.write re-exports both names)."""

from __future__ import annotations

import difflib


def _unified_diff(path: str, old: bytes, new: bytes) -> str:
    def lines(data: bytes) -> list[str]:
        # Physical LF only: CRLF, lone CR and Unicode separators stay content.
        parts = data.decode("utf-8", "replace").split("\n")
        return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])

    out: list[str] = []
    for record in difflib.unified_diff(
        lines(old), lines(new), fromfile=path, tofile=f"{path} (after)", n=3
    ):
        out.append(record)
        if not record.endswith("\n"):  # EOF without LF: git needs the marker
            out.append("\n\\ No newline at end of file\n")
    return "".join(out)


def _bytes_changed(old: bytes, new: bytes) -> int:
    """Bytes rewritten/differing (not a length delta).

    Same value as a whole-file byte SequenceMatcher (sum over non-equal
    opcodes of max(i2-i1, j2-j1)), but without its quadratic cost: strip the
    common prefix and suffix, diff the middle by line, and run the byte-level
    matcher only inside each replaced line block. Pure insert/delete blocks
    count their byte length directly.
    """
    if old == new:
        return 0
    limit = min(len(old), len(new))
    head = 0
    while head < limit and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < limit - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old_mid = old[head : len(old) - tail]
    new_mid = new[head : len(new) - tail]
    old_lines = old_mid.splitlines(keepends=True)
    new_lines = new_mid.splitlines(keepends=True)
    line_matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    total = 0
    for tag, i1, i2, j1, j2 in line_matcher.get_opcodes():
        if tag == "equal":
            continue
        block_old = b"".join(old_lines[i1:i2])
        block_new = b"".join(new_lines[j1:j2])
        if not block_old or not block_new:
            total += max(len(block_old), len(block_new))
            continue
        matcher = difflib.SequenceMatcher(a=block_old, b=block_new, autojunk=False)
        total += sum(
            max(bi2 - bi1, bj2 - bj1)
            for btag, bi1, bi2, bj1, bj2 in matcher.get_opcodes()
            if btag != "equal"
        )
    return total
