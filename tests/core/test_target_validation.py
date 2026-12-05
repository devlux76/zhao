"""Repository target hooks without language policy in the zero-pack core."""

from dataclasses import replace
from pathlib import Path

import pytest

from zhao import checks, nav, rename, tx, txn
from zhao.sdk import CheckSpec, CheckTargetError
from tests.core.test_tx_and_checks import TxDemoPack, _activate, _registry, _FakeDocker


class TargetDemo(TxDemoPack):
    def definition_name_range(self, tree, byte):
        head = tree.source[byte:].split(b"(", 1)[0]
        return byte + 4, byte + len(head)

    def validate_source(self, root, path, source):
        target = Path(root) / 'runtime-target'
        if not target.exists():
            return {'ok': False, 'errors': [], 'error_code': 'target_missing',
                    'detail': 'Declare runtime-target', 'metadata': {'target': None}}
        metadata = {'target': target.read_text(), 'root': root, 'validator': 'demo'}
        errors = ([{'start_byte': 0, 'end_byte': 1, 'type': 'TARGET'}]
                  if b'blocked' in source else [])
        return {'ok': not errors, 'errors': errors, 'metadata': metadata}


def test_target_hook_shared_by_diagnostics_preview_apply_and_rename(tmp_path):
    reg = _registry(TargetDemo())
    repo = _activate(tmp_path, {'a.demo': 'def f():\n    return 1\n'}, reg)
    try:
        missing = tx.text_edit(repo, 'a.demo', '1', '2', apply=True, pack_registry=reg)
        assert missing['error']['code'] == 'target_missing'
        assert (repo.root / 'a.demo').read_text().endswith('return 1\n')
        (repo.root / 'runtime-target').write_text('v1')
        diagnostics = nav.diagnostics(repo, 'a.demo', pack_registry=reg)
        for apply in (False, True):
            refused = tx.text_edit(repo, 'a.demo', '1', 'blocked', apply=apply, pack_registry=reg)
            assert refused['error']['code'] == 'syntax_rejected'
            assert refused['validation']['files']['a.demo']['metadata'] == diagnostics['metadata']
        renamed = rename.preview_rename(repo, 'a.demo', 'f', 'blocked', pack_registry=reg)
        assert renamed['error']['code'] == 'syntax_rejected'
        preview = rename.preview_rename(repo, 'a.demo', 'f', 'g', pack_registry=reg)
        assert preview['ok'] and preview['validation']['ok']
        assert preview['validation']['files']['a.demo']['metadata'] == diagnostics['metadata']
        applied = rename.apply_rename(repo, 'a.demo', 'f', 'g', pack_registry=reg)
        assert applied['applied']
        assert applied['validation'] == preview['validation']
        for apply in (False, True):
            result = tx.text_edit(repo, 'a.demo', '1', '2', apply=apply, pack_registry=reg)
            assert result['validation']['ok']
            assert result['validation']['files']['a.demo']['metadata'] == diagnostics['metadata']
    finally:
        repo.close()


def test_stage_and_status_validate_against_repo_root_not_cwd(tmp_path, monkeypatch):
    reg = _registry(TargetDemo())
    repo = _activate(tmp_path, {'a.demo': 'def f():\n    return 1\n'}, reg)
    try:
        (repo.root / 'runtime-target').write_text('repo-target')
        elsewhere = tmp_path / 'elsewhere'
        elsewhere.mkdir()
        (elsewhere / 'runtime-target').write_text('cwd-target')
        monkeypatch.chdir(elsewhere)
        tx_id = txn.begin(repo)['tx']
        staged = txn.stage(repo, tx_id, 'text_edit', [
            {'op': 'text_edit', 'path': 'a.demo', 'find': '1', 'replace': '2'},
        ], pack_registry=reg)
        assert staged['ok'] is True
        assert staged['validation']['a.demo']['metadata']['target'] == 'repo-target'
        status = txn.status(repo, tx_id, pack_registry=reg)
        assert status['validation']['a.demo']['ok'] is True
        assert status['validation']['a.demo']['metadata']['target'] == 'repo-target'
    finally:
        repo.close()


def _resolve(spec, root):
    target = Path(root) / 'runtime-target'
    if not target.exists():
        raise CheckTargetError('Declare runtime-target', {'target': None})
    return replace(spec, image='demo:' + target.read_text(), for_repo=None), {'target': target.read_text()}


def test_target_check_metadata_and_refresh_skip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = CheckSpec('unresolved', ('check',), ('.demo',), for_repo=_resolve)
    class Other(TxDemoPack):
        language_id = 'other'
        extensions = ('.other',)
    reg = _registry(TargetDemo(spec), Other(CheckSpec('other:1', ('check',), ('.other',))))
    docker = _FakeDocker({})
    with pytest.warns(RuntimeWarning, match='Skipping.*runtime-target'):
        result = checks.refresh_images(pack_registry=reg, docker=docker)
    assert [r.image for r in result] == ['other:1']
    (tmp_path / 'a.demo').write_text('value')
    missing = checks.check_repo(tmp_path, ['a.demo'], pack_registry=reg, docker=docker)
    assert not missing.ok and missing.metadata == {'target': None}
    (tmp_path / 'runtime-target').write_text('v1')
    checks.refresh_images(pack_registry=reg, docker=docker)
    checked = checks.check_repo(tmp_path, ['a.demo'], pack_registry=reg, docker=docker)
    assert checked.ok and checked.as_dict()['metadata'] == {'target': 'v1'}
    assert checked.checks[0].image == 'demo:v1'


def test_refresh_all_unresolved_fails_but_zero_packs_still_supported(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    spec = CheckSpec('unresolved', ('check',), ('.demo',), for_repo=_resolve)
    with pytest.warns(RuntimeWarning), pytest.raises(CheckTargetError, match='runtime-target'):
        checks.refresh_images(pack_registry=_registry(TargetDemo(spec)), docker=_FakeDocker({}))
    assert checks.refresh_images(pack_registry=_registry(), docker=_FakeDocker({})) == []
