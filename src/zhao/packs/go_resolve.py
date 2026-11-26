"""Go pack resolution impl (language-abstraction.md §2/§3, bug 3f80bdc sprint b).

Module-candidate GENERATION + the rule-2 target lookup + the dot-free qualified
call encoding that lets Go's package-qualified calls use the FROZEN language-
neutral rule engine (resolve._resolve_core) without any core edit.

Contract fit (the third-language validation point): the core resolves only
dot-free ``call`` refs, and cross-file resolution flows solely through rule 2
(``t in imp.names`` -> mapper -> target_ids). Go's ``pkg.Func`` is a selector
expression, so the pack stores a package-qualified call as the dot-free target
``"pkg__Func"`` (``qualified_target``; double underscore can never collide with a
``Receiver/Name`` method name_path). GoPack.analyze_imports builds a per-call
"virtual import site" binding exactly that name, so rule 2 maps the import path
to the exactly-one present package file (``module_candidates`` + the core's
``_exactly_one``) and ``target_ids`` looks the function up there, refusing
unexported names (Go package-boundary visibility). Non-package selector calls
(methods, chained selectors) stay ``attribute_call`` and are conservatively
unresolved, like Python/TS attribute calls. Pure over callbacks so the graph-
backed resolve_ref and the bulk MapResolver share it identically (m1.4 §2.1 shape
identity). Import-path/node names were PROBED against tree-sitter-go 0.25.0.
"""

import posixpath


def qualified_target(qualifier: str, func: str) -> str:
    """Dot-free encoding of a package-qualified call target (``pkg__Func``).

    The shared core refuses dotted targets, so the pack stores the qualifier and
    function joined by ``__`` (never ``/``, which delimits method name_paths). The
    matching virtual import binding (GoPack.analyze_imports) uses the same form.
    """
    return qualifier + "__" + func


def package_name(path: str) -> str:
    """The package name an import path binds by default: its last path segment."""
    return path.rsplit("/", 1)[-1] if path else ""


def module_candidates(file: str, module: str) -> list[str]:
    """Conservative import-path -> repo-file candidates (no GOPATH/go.mod guess).

    A single-segment path (``fmt``) is standard library: never mapped ([]). For a
    multi-segment path, drop leading domain-like segments (contain '.'), then
    generate, in order: the package dir + representative file at repo root
    (``pkg/pkg.go``), the single-file root form (``pkg.go``), the non-domain import
    path dir (``proj/pkg/pkg.go``), and the importing file's own dir + ancestor
    source roots (nearest first). The core's exactly-one-present selection
    (map_module) refuses ambiguity; an external path with no present candidate
    stays unresolved. Multi-file packages / arbitrary file names are a
    characterized wave-1 recall gap. Order is shared by the graph-backed and bulk
    map-backed mappers (m1.4 §2.1); duplicates dropped, first occurrence kept.
    """
    if not module or "/" not in module:
        return []  # single-segment = stdlib; no GOPATH/module guessing
    segs = module.split("/")
    while segs and "." in segs[0]:
        segs = segs[1:]
    if not segs:
        return []
    pkg = segs[-1]
    rel = "/".join(segs)
    candidates = [pkg + "/" + pkg + ".go", pkg + ".go", rel + "/" + pkg + ".go"]
    d = posixpath.dirname(file)
    while d:
        candidates.append(d + "/" + pkg + "/" + pkg + ".go")
        candidates.append(d + "/" + pkg + ".go")
        d = posixpath.dirname(d)
    seen: set[str] = set()
    out: list[str] = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def target_ids(f: str, n: str, plain_ids, analysis_for, hop_mapper) -> list[int]:
    """Symbol ids a Go import of function ``n`` from package-file ``f`` binds.

    Rule 2 already mapped the import path to the exactly-one present package file
    and recovered the function name (source_name); the wave-1 hop is a direct
    DEFINES lookup (Go has no Python-style __init__ re-export). Go visibility:
    only an EXPORTED (upper-case initial) identifier crosses a package boundary,
    so an unexported name ⇒ [] even if the file defines it (zero-FP). An absent
    name ⇒ []. plain_ids is graph- or map-backed, so cold and per-file paths agree.
    """
    if not n or not n[0].isupper():
        return []
    return plain_ids(f, n)