"""Validate recovery packaging without loading or changing platform binaries."""
import importlib.util
import io
import json
from pathlib import Path
import tarfile

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / 'FlopsDesktop/scripts/repackage-headless.py'
_spec = importlib.util.spec_from_file_location('headless_repackage', _SCRIPT)
assert _spec and _spec.loader
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)


def _source(tmp_path, target=None):
    root = 'flops-headless-darwin-arm64'
    source = tmp_path / 'old.tar.gz'
    with tarfile.open(source, 'w:gz') as tar:
        for name, data in [('._' + root, b'metadata'),
                           (root + '/bin/flops', b'#!/bin/sh\n'),
                           (root + '/bin/flops-core/flops-core', b'core-binary'),
                           (root + '/bin/flops-cli/flops-cli', b'cli-binary'),
                           (root + '/bin/flops-cli/_internal/cli_version.txt', b'0.1.60\n'),
                           (root + '/bin/flops-cli/_internal/Python.framework/Python', b'python-library')]:
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o755
            tar.addfile(member, io.BytesIO(data))
        member = tarfile.TarInfo(root + '/bin/flops-cli/_internal/Python')
        member.type = tarfile.SYMTYPE
        member.linkname = target or '/private/tmp/old/build/cli/darwin/flops-cli/_internal/Python.framework/Python'
        tar.addfile(member)
    changelog = tmp_path / 'changes.json'
    changelog.write_text(json.dumps([{'version': '0.1.61', 'changes': ['fixed']}]))
    return source, changelog


def test_repackage_preserves_input_and_binary_bytes(tmp_path):
    source, changes = _source(tmp_path)
    original = source.read_bytes()
    output = tmp_path / 'new.tar.gz'
    report = _module.repackage(source, output, '0.1.61', changes)
    assert source.read_bytes() == original
    assert report['repaired_links'] == 1 and len(report['binary_sha256']) == 2
    with tarfile.open(output) as tar:
        names = tar.getnames()
        assert not any(name.startswith('._') for name in names)
        root = 'flops-headless-darwin-arm64'
        assert tar.getmember(root + '/bin/flops-cli/_internal/Python').linkname == 'Python.framework/Python'
        assert tar.extractfile(root + '/bin/flops-cli/_internal/cli_version.txt').read() == b'0.1.61\n'
        assert tar.extractfile(root + '/bin/flops-core/flops-core').read() == b'core-binary'
    with pytest.raises(ValueError, match='new artifact'):
        _module.repackage(source, output, '0.1.61', changes)


@pytest.mark.parametrize('target', ['/etc/passwd', '../../../outside', 'missing', 'Python'])
def test_repackage_rejects_unknown_escape_dangling_and_cycle(tmp_path, target):
    source, changes = _source(tmp_path, target)
    output = tmp_path / 'new.tar.gz'
    with pytest.raises((ValueError, OSError, RuntimeError)):
        _module.repackage(source, output, '0.1.61', changes)
    assert not output.exists()
