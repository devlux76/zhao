"""_bytes_changed: fast line-then-byte implementation must equal the old
whole-file byte SequenceMatcher (kept here as the oracle) and stay fast."""

import difflib
import time

from zhao.write import _bytes_changed


def _oracle(old: bytes, new: bytes) -> int:
    """The pre-fix implementation: quadratic byte-level SequenceMatcher."""
    matcher = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    )


BASE = (
    b"import os\n"
    b"\n"
    b"def retry_wait_ms(attempt):\n"
    b"    return 100 * attempt\n"
    b"\n"
    b"def run(n):\n"
    b"    for i in range(n):\n"
    b"        print(retry_wait_ms(i))\n"
)

CASES = {
    "identical": (BASE, BASE),
    "single_char": (BASE, BASE.replace(b"attempt", b"attemps")),
    "multi_site_rename": (
        BASE,
        BASE.replace(b"retry_wait_ms", b"retry_delay_ms"),
    ),
    "insertion": (BASE, BASE + b"\nx = 1\n"),
    "deletion": (BASE, BASE[: BASE.index(b"def run")]),
    "crlf": (
        BASE.replace(b"\n", b"\r\n"),
        BASE.replace(b"\n", b"\r\n").replace(b"100", b"250"),
    ),
    "non_utf8": (
        b"a = '\xff\xfe\x00'\nb = 2\n",
        b"a = '\xfe\xff\x00'\nb = 3\n",
    ),
    "empty_old": (b"", b"hello\nworld\n"),
    "empty_new": (b"hello\nworld\n", b""),
}


def test_matches_oracle_on_small_cases():
    for name, (old, new) in CASES.items():
        assert _bytes_changed(old, new) == _oracle(old, new), name


def test_performance_on_15kb_rename_under_half_second():
    lines = []
    renamed = set()
    for i in range(330):
        if i % 43 == 3 and len(renamed) < 7:
            renamed.add(i)
            lines.append(f"    x{i} = retry_wait_ms({i}) + retry_wait_ms(1)\n")
        else:
            lines.append(f"    value_{i} = compute_thing(alpha, beta_{i}, 'text {i}')\n")
    old = "".join(lines).encode()
    new = old.replace(b"retry_wait_ms", b"retry_delay_ms")
    assert 12_000 <= len(old) <= 20_000
    start = time.perf_counter()
    result = _bytes_changed(old, new)
    elapsed = time.perf_counter() - start
    assert result > 0
    assert elapsed < 0.5, f"took {elapsed:.2f}s"
