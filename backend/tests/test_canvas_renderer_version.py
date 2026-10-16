"""Artifact mismatch must fail before invoking a browser or any task write."""
import ast
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
import pytest


def test_renderer_version_and_content_integrity(tmp_path):
    source=Path(__file__).parents[1]/'agent/tools/flowtask/placement.py'
    tree=ast.parse(source.read_text())
    fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='load_renderer')
    directory=tmp_path/'FlopsWeb/dist/task-placement'
    directory.mkdir(parents=True)
    (directory/'placement.js').write_text('javascript')
    (directory/'placement.css').write_text('css')
    manifest={'coreCommit':'expected','bundleSha256':hashlib.sha256(b'javascript').hexdigest(),
              'cssSha256':hashlib.sha256(b'css').hexdigest(),'sourceDirty':False}
    path=directory/'manifest.json';path.write_text(json.dumps(manifest))
    env=dict(Any=Any,cast=cast,json=json,hashlib=hashlib,_BUNDLE_DIR=directory,
             subprocess=SimpleNamespace(check_output=lambda *a,**k:'expected\n'))
    exec(compile(ast.Module(body=[fn],type_ignores=[]),str(source),'exec'),env)
    assert env['load_renderer']()[2]['coreCommit']=='expected'
    manifest['coreCommit']='stale';path.write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError,match='version differs'):env['load_renderer']()
    manifest['coreCommit']='expected';path.write_text(json.dumps(manifest))
    (directory/'placement.js').write_text('mixed artifact')
    with pytest.raises(RuntimeError,match='hash mismatch'):env['load_renderer']()
