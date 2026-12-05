"""Repository Python syntax target, independent of Zhao's runtime.

AST feature versions are best-effort grammar checks, not an import, type or
runtime compatibility guarantee. No project code is executed or imported.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.version import Version


class TargetError(ValueError):
    def __init__(self, code: str, detail: str, info: dict):
        super().__init__(detail)
        self.code, self.info = code, info


def _minimum(spec: str) -> str:
    """Find the first allowed minor, considering patch bounds/exclusions.

    A lower bound is required: an upper bound alone isn't a minimum promise.
    Prerelease targets are deliberately unsupported in this first iteration.
    """
    constraints = SpecifierSet(spec)
    bounds = []
    patches = {0, 1}
    minors = {0}
    for s in constraints:
        v = Version(s.version.removesuffix('.*'))
        if v.is_prerelease or v.is_postrelease or v.is_devrelease:
            raise ValueError('prerelease/postrelease targets are unsupported')
        if s.operator in ('>=', '>', '==', '~='):
            bounds.append(v)
        patches.update((v.micro, v.micro + 1))
        if v.major == 3:
            minors.update((v.minor, v.minor + 1))
    if not bounds:
        raise ValueError('requires-python must declare a lower bound')
    python3_bounds = [v.minor for v in bounds if v.major == 3]
    if not python3_bounds:
        raise ValueError('a stable Python 3 lower bound is required')
    # Only constraint boundaries can change membership: avoid iterating up
    # to an arbitrarily large minor supplied by repository metadata.
    for minor in sorted(minors):
        if any(Version(f'3.{minor}.{patch}') in constraints for patch in sorted(patches)):
            return f'3.{minor}'
    raise ValueError('no supported stable Python 3 minimum can be determined')


def resolve_target(root: Path, override: str | None = None) -> dict:
    """Override > ZHAO_PYTHON_TARGET > project.requires-python; never dev pin."""
    info = {'target': None, 'source': None, 'requires_python': None,
            'validator': None, 'check': 'syntax', 'coverage': 'minimum-only'}
    selected = override if override is not None else os.environ.get('ZHAO_PYTHON_TARGET')
    if selected is not None:
        info['source'] = 'override' if override is not None else 'ZHAO_PYTHON_TARGET'
        if not isinstance(selected, str) or not re.fullmatch(r'3\.[0-9]+', selected):
            raise TargetError('python_target_invalid', 'Python override must be 3.<minor>.', info)
        info['target'] = selected
        return info
    info['source'] = 'pyproject.toml:project.requires-python'
    try:
        data = tomllib.loads((Path(root) / 'pyproject.toml').read_text(encoding='utf-8'))
        spec = data.get('project', {}).get('requires-python')
        if spec is None:
            raise FileNotFoundError
        info['requires_python'] = spec
        if not isinstance(spec, str):
            raise ValueError('requires-python must be a string')
        info['target'] = _minimum(spec)
    except FileNotFoundError:
        raise TargetError('python_target_missing',
                          'Declare project.requires-python in the active root pyproject.toml '
                          'or set ZHAO_PYTHON_TARGET=3.<minor>; .python-version is a dev pin.', info) from None
    except (OSError, UnicodeError, ValueError, AttributeError) as exc:
        raise TargetError('python_target_invalid', f'Cannot resolve Python minimum: {exc}', info) from exc
    return info


# The subprocess only parses bytes received on stdin; it never executes them.
_PARSE = """
import ast, json, sys
try:
    ast.parse(sys.stdin.buffer.read(), filename=sys.argv[1])
except (SyntaxError, ValueError) as exc:
    print(json.dumps(dict(message=str(getattr(exc, 'msg', exc)),
                          lineno=getattr(exc, 'lineno', 1), offset=getattr(exc, 'offset', 1))))
else:
    print('null')
"""


@dataclass
class PythonValidator:
    info: dict
    executable: str | None = None

    def error(self, source: bytes, path: str) -> SyntaxError | None:
        if self.executable is None:
            try:
                ast.parse(source, filename=path, feature_version=tuple(map(int, self.info['target'].split('.'))))
            except SyntaxError as exc:
                return exc
            except ValueError as exc:
                return SyntaxError(str(exc), (path, 1, 1, ''))
            return None
        try:
            proc = subprocess.run([self.executable, '-I', '-S', '-c', _PARSE, path],
                                  input=source, capture_output=True, timeout=10)
            if proc.returncode:
                raise ValueError(proc.stderr.decode('utf-8', 'replace')[:500])
            error = json.loads(proc.stdout)
            if error:
                return SyntaxError(error['message'], (path, error['lineno'] or 1, error['offset'] or 1, ''))
            return None
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise TargetError('python_validator_unavailable', f'Target validator failed: {exc}', self.info) from exc


def validator_for(root: Path, override: str | None = None) -> PythonValidator:
    info = resolve_target(root, override)
    major, minor = map(int, info['target'].split('.'))
    # ast.parse only emulates earlier grammars. Never treat a future version
    # argument accepted by CPython as proof that it implements that grammar.
    if (3, 7) <= (major, minor) <= sys.version_info[:2]:
        info['validator'] = f'ast.feature_version={major}.{minor} (CPython {sys.version.split()[0]}; best-effort)'
        return PythonValidator(info)
    try:
        found = subprocess.run(['uv', 'python', 'find', '--no-project', '--no-python-downloads', info['target']],
                               capture_output=True, text=True, timeout=5)
        if found.returncode:
            raise ValueError(found.stderr.strip()[:500])
        executable = found.stdout.strip()
        probe = subprocess.run([executable, '-I', '-S', '-c',
                                'import sys; print("%s.%s" % sys.version_info[:2])'],
                               capture_output=True, text=True, timeout=5)
        if probe.returncode or probe.stdout.strip() != info['target']:
            raise ValueError('discovered interpreter does not match requested version')
        info['validator'] = f'interpreter:{executable}'
        return PythonValidator(info, executable)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise TargetError('python_validator_unavailable',
                          f"Python {info['target']} target interpreter unavailable; Zhao runs "
                          f"Python {sys.version.split()[0]}. Install it with `uv python install "
                          f"{info['target']}` or configure an available matching interpreter. {exc}", info) from exc
