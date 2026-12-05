"""Issue #223: target syntax validation independent of the engine/dev runtime."""

import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from zhao import container_check, read, write, write_create
from zhao.edit_guard import compile_errors
from zhao.python_target import TargetError, resolve_target, validator_for
from test_container_check import FakeDocker


@pytest.fixture(autouse=True)
def actual_metadata(monkeypatch, legacy_python_target):
    monkeypatch.delenv('ZHAO_PYTHON_TARGET')


def project(root, requirement='>=3.12'):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'pyproject.toml').write_text(f'[project]\nrequires-python = "{requirement}"\n')
    return root


@pytest.mark.parametrize('spec,minimum', [
    ('>=3.12', '3.12'), ('>=3.12.4,<3.15', '3.12'),
    ('~=3.12.1', '3.12'), ('==3.13.*', '3.13'),
    ('>3.12', '3.12'), ('>=3.12,!=3.12.*', '3.13'),
])
def test_minimum_resolution(tmp_path, spec, minimum):
    assert resolve_target(project(tmp_path, spec))['target'] == minimum


@pytest.mark.parametrize('spec', ['<3.14', '>=3.14,<3.12', 'invalid', '>=3.15rc1', '>=4'])
def test_unusable_requirement_is_actionable(tmp_path, spec):
    with pytest.raises(TargetError, match='Cannot resolve Python minimum') as exc:
        resolve_target(project(tmp_path, spec))
    assert exc.value.code == 'python_target_invalid'
    assert exc.value.info['validator'] is None


def test_dev_pin_does_not_raise_minimum(tmp_path):
    project(tmp_path)
    (tmp_path / '.python-version').write_text('3.14\n')
    result = resolve_target(tmp_path)
    assert result['target'] == '3.12'
    assert result['source'] == 'pyproject.toml:project.requires-python'


def test_override_wins_even_without_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv('ZHAO_PYTHON_TARGET', '3.13')
    assert resolve_target(tmp_path)['target'] == '3.13'
    assert resolve_target(tmp_path, '3.12')['target'] == '3.12'
    monkeypatch.setenv('ZHAO_PYTHON_TARGET', '')
    with pytest.raises(TargetError) as exc:
        resolve_target(tmp_path)
    assert exc.value.code == 'python_target_invalid'


@pytest.mark.parametrize('metadata', [None, '[project]\nname="test"\n'])
def test_missing_metadata_never_uses_host(tmp_path, metadata):
    if metadata:
        (tmp_path / 'pyproject.toml').write_text(metadata)
    (tmp_path / '.python-version').write_text('3.14')
    result = write.validate(b'x = 1\n', 'a.py', root=tmp_path)
    assert not result.ok and result.error_code == 'python_target_missing'
    assert result.python['target'] is None
    assert result.python['source'] == 'pyproject.toml:project.requires-python'
    assert 'ZHAO_PYTHON_TARGET' in result.reason


def test_malformed_metadata_and_nonpython_are_separate(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('[bad')
    py = write.validate(b'x = 1\n', 'a.py', root=tmp_path)
    assert py.error_code == 'python_target_invalid'
    assert write.validate(b'const x = 1;\n', 'a.ts', root=tmp_path).ok


@pytest.mark.parametrize('minor,rejected', [('3.12', True), ('3.14', False)])
def test_template_string_target_grammar(tmp_path, minor, rejected):
    project(tmp_path, f'>={minor}')
    validator = validator_for(tmp_path)
    errors = compile_errors('example.py', b'message = t"hello"\n', validator=validator)
    assert bool(errors) is rejected
    assert validator.info['target'] == minor
    assert 'ast.feature_version' in validator.info['validator']
    assert validator.info['coverage'] == 'minimum-only'
    assert write.validate(b'message = t"hello"\n', 'example.py', root=tmp_path).ok is not rejected


def test_future_target_does_not_silently_use_host(tmp_path, monkeypatch):
    project(tmp_path, '>=3.99')
    def missing(*args, **kwargs):
        raise FileNotFoundError('uv missing')
    monkeypatch.setattr(subprocess, 'run', missing)
    result = write.validate(b'x = 1', 'a.py', root=tmp_path)
    assert not result.ok and result.error_code == 'python_validator_unavailable'
    assert result.python['target'] == '3.99'
    assert '3.99' in result.reason and sys.version.split()[0] in result.reason


def test_interpreter_fallback_parses_without_executing_source(tmp_path, monkeypatch):
    import zhao.python_target as target
    project(tmp_path, '>=3.14')
    # Simulate Zhao running an older Python: discovery still verifies the child.
    monkeypatch.setattr(target.sys, 'version_info', (3, 12))
    real_run = subprocess.run
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args[:3] == ['uv', 'python', 'find']:
            return subprocess.CompletedProcess(args, 0, sys.executable + '\n', '')
        return real_run(args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', run)
    validator = validator_for(tmp_path)
    sentinel = tmp_path / 'executed'
    assert validator.error(f'open({str(sentinel)!r}, "w").close()\nx=t"ok"\n'.encode(), 'a.py') is None
    assert not sentinel.exists()
    assert validator.error(b'x =\n', 'a.py') is not None
    assert '--no-python-downloads' in calls[0]
    assert validator.info['validator'].startswith('interpreter:')


def test_diagnostics_preview_apply_and_wire_share_target(tmp_path, monkeypatch):
    from zhao.indexer import index_repo
    from zhao.mcp_wire import _val, _write_refusal
    root = project(tmp_path / 'repo')
    source = b'def f():\n    return 1\n'
    (root / 'a.py').write_bytes(source)
    repo = read.activate_repo(root, state_dir=tmp_path / 'state')
    try:
        index_repo(root, repo.graph)
        preview = write.preview_text_edit(repo, 'a.py', 'return 1', 'return t"ok"')
        applied = write.apply_text_edit(repo, 'a.py', 'return 1', 'return t"ok"')
        assert not preview.ok and not applied.applied
        assert preview.error_code == applied.error_code == 'syntax_rejected'
        assert applied.validation == preview.validation
        assert (root / 'a.py').read_bytes() == source
        assert not list((tmp_path / 'state').rglob('journal.db'))
        info = preview.validation.python
        assert info['target'] == '3.12'
        assert _val(preview.validation)['python_validation'] == info
        wire = json.loads(_write_refusal(preview).content[0].text)
        assert wire['validation']['python_validation'] == info
        diagnostics = read.diagnostics(repo, 'a.py', source=b'def f():\n    return t"ok"\n')
        assert diagnostics['parse_errors']
        assert diagnostics['python_validation'] == info
        # Successful preview/apply also expose the validator.
        preview = write.preview_replace_body(repo, 'a.py', 'f', 'return 2')
        applied = write.apply_replace_body(repo, 'a.py', 'f', 'return 2')
        assert preview.ok and applied.applied
        assert applied.validation.python == preview.validation.python == info
        # Separate roots cannot inherit the last project's target.
        other = project(tmp_path / 'other', '>=3.14')
        assert validator_for(other).info['target'] == '3.14'
        assert validator_for(root).info['target'] == '3.12'
    finally:
        repo.graph.conn.close()
        repo.graph.db.close()


def test_create_and_container_check_use_same_target(tmp_path):
    root = project(tmp_path)
    repo = SimpleNamespace(root=root)
    preview = write_create.preview_create_file(repo, 'a.py', 'x = 1\n')
    assert preview.ok and preview.validation.python['target'] == '3.12'
    docker = FakeDocker()
    result = container_check.check_repo(root, ['a.py'], {'a.py': preview.new_source}, docker=docker)
    assert result.ok
    assert result.checks[0].image == 'python:3.12'
    assert result.python_validation['target'] == preview.validation.python['target']
    assert result.python_validation['validator'] == 'container:python:3.12 (py_compile)'
    assert not any('latest' in str(call) for call in docker.calls)


def test_missing_target_refuses_before_docker(tmp_path):
    (tmp_path / 'a.py').write_text('x = 1')
    docker = FakeDocker()
    result = container_check.check_repo(tmp_path, ['a.py'], docker=docker)
    assert not result.ok and 'requires-python' in result.error
    assert result.python_validation['target'] is None
    assert not docker.calls


def test_mcp_target_metadata_and_missing_target_refusal(tmp_path):
    from mcp import StdioServerParameters
    from m2.mcp_util import activate, call, connected, ok, run

    root = project(tmp_path / 'repo')
    (root / '.python-version').write_text('3.14')
    (root / 'a.py').write_text('def f():\n    return 1\n')
    missing = tmp_path / 'missing'
    missing.mkdir()
    (missing / 'a.py').write_text('def f():\n    return 1\n')
    params = StdioServerParameters(command=sys.executable, args=['-m', 'zhao.mcp_server'],
                                  env={'ZHAO_STATE_DIR': str(tmp_path / 'state')}, cwd=str(tmp_path))

    async def scenario():
        async with connected(params) as (session, _):
            await activate(session, root)
            diagnostics = await ok(session, 'diagnostics', {'path': 'a.py'})
            assert diagnostics['python_validation']['target'] == '3.12'
            for apply in [False, True]:
                failed, payload = await call(session, 'replace_body',
                                             {'path': 'a.py', 'name_path': 'f',
                                              'code': 'return t"bad"', 'apply': apply})
                assert failed and payload['error']['code'] == 'syntax_rejected'
                assert payload['validation']['python_validation'] == diagnostics['python_validation']
            for tool, args in [
                ('insert_adjacent', {'name_path': 'f', 'position': 'after', 'code': 'def g():\n    return t"bad"'}),
                ('apply_batch', {'ops': [{'op': 'replace_body', 'name_path': 'f', 'code': 'return t"bad"'}]}),
                ('create_file', {'path': 'new.py', 'content': 'x = t"bad"\n'}),
            ]:
                failed, payload = await call(session, tool, {'path': 'a.py', **args})
                assert failed and payload['error']['code'] == 'syntax_rejected'
                assert payload['validation']['python_validation']['target'] == '3.12'
            renamed = await ok(session, 'rename', {'path': 'a.py', 'name_path': 'f', 'new_name': 'g'})
            assert renamed['validation']['python_validation']['target'] == '3.12'
            (root / 'pyproject.toml').write_text('[project]\nrequires-python = ">=3.14"\n')
            preview = await ok(session, 'replace_body', {'path': 'a.py', 'name_path': 'f', 'code': 'return t"ok"'})
            assert preview['validation']['python_validation']['target'] == '3.14'
            applied = await ok(session, 'replace_body', {'path': 'a.py', 'name_path': 'f',
                                                        'code': 'return t"ok"', 'apply': True})
            assert applied['validation']['python_validation'] == preview['validation']['python_validation']
            await activate(session, missing)
            diagnostics = await ok(session, 'diagnostics', {'path': 'a.py', 'root': str(missing)})
            assert diagnostics['validation_error']['code'] == 'python_target_missing'
            failed, payload = await call(session, 'replace_body', {'path': 'a.py', 'name_path': 'f',
                                                                  'code': 'return 2', 'apply': True, 'root': str(missing)})
            assert failed and payload['error']['code'] == 'python_target_missing'
            assert payload['validation']['python_validation']['target'] is None
            assert 'requires-python' in payload['error']['detail']
            assert (missing / 'a.py').read_text() == 'def f():\n    return 1\n'
    run(scenario())


def test_refresh_prepares_target_image_and_cli_reports_missing_metadata(tmp_path, monkeypatch, capsys):
    from zhao import cli
    from zhao.packs.checks import PYTHON_CHECK
    monkeypatch.chdir(project(tmp_path))
    monkeypatch.setattr(container_check, 'check_specs', lambda: [PYTHON_CHECK])
    docker = FakeDocker()
    refreshed = list(container_check.refresh_images(docker=docker))
    assert refreshed[0][0] == 'python:3.12'
    assert ('pull', 'python:3.12') in docker.calls
    (tmp_path / 'pyproject.toml').unlink()
    assert cli.main(['images', 'refresh']) == 1
    assert 'requires-python' in capsys.readouterr().err


def test_existing_incompatibility_cannot_disable_target_guard(tmp_path):
    from zhao.indexer import index_repo
    root = project(tmp_path / 'repo', '>=3.9')
    source = (b'def existing(x):\n    match x:\n        case 1: return 1\n\n'
              b'def edited(x):\n    return x\n')
    target = root / 'a.py'
    target.write_bytes(source)
    repo = read.activate_repo(root, state_dir=tmp_path / 'state')
    try:
        index_repo(root, repo.graph)
        code = 'match x:\n    case 2: return 2'
        preview = write.preview_replace_body(repo, 'a.py', 'edited', code)
        applied = write.apply_replace_body(repo, 'a.py', 'edited', code)
        assert not preview.ok and not applied.applied
        assert preview.error_code == applied.error_code == 'syntax_rejected'
        assert preview.validation.python['target'] == '3.9'
        assert target.read_bytes() == source
        assert not list((tmp_path / 'state').rglob('journal.db'))
        # Failing closed still permits repairing the file's only incompatibility.
        repaired = write.apply_replace_body(repo, 'a.py', 'existing', 'return x')
        assert repaired.applied
        assert not read.diagnostics(repo, 'a.py')['parse_errors']
    finally:
        repo.graph.conn.close()
        repo.graph.db.close()


def test_unrelated_existing_error_does_not_allow_new_unsupported_syntax(tmp_path):
    root = project(tmp_path, '>=3.12')
    before = b'class Empty:\n\ndef edited():\n    return 1\n'
    after = before.replace(b'return 1', b'return t"new incompatibility"')
    result = write.validate(after, 'a.py', before, root=root)
    assert not result.ok
    # Even a syntax-preserving edit refuses while the unrelated error remains.
    assert not write.validate(before.replace(b'return 1', b'return 2'),
                              'a.py', before, root=root).ok


def test_go_only_refresh_continues_after_unresolved_python(tmp_path, monkeypatch, capsys):
    from zhao import cli
    from zhao.packs.checks import GO_CHECK, PYTHON_CHECK
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'main.go').write_text('package main\nfunc main() {}\n')
    monkeypatch.setattr(container_check, 'check_specs', lambda: [PYTHON_CHECK, GO_CHECK])
    docker = FakeDocker()
    monkeypatch.setattr(container_check, 'Docker', lambda: docker)
    assert cli.main(['images', 'refresh']) == 0
    captured = capsys.readouterr()
    assert 'golang:latest' in captured.out
    assert 'requires-python' in captured.err and 'skip' in captured.err.lower()
    assert ('pull', 'golang:latest') in docker.calls
    assert not any('python' in str(call) for call in docker.calls)
