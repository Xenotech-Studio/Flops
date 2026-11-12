import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("doc_ref_checker", ROOT / "scripts/check_doc_refs.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


@pytest.fixture
def snapshot_checker(tmp_path, monkeypatch):
    repository = tmp_path / "existing-checkout"
    repository.mkdir()
    working_source = repository / "example.py"
    working_source.write_text("unrelated WIP\ndef entry():\n    pass\n")
    index = repository / "index-placeholder"
    index.write_bytes(b"another author's staged content")
    monkeypatch.setattr(checker, "ROOT", repository)
    original_run = subprocess.run
    requested = []

    def resolve(arguments, **kwargs):
        requested.append(arguments[-1])
        return "a" * 40 + "\n"

    monkeypatch.setattr(checker.subprocess, "check_output", resolve)

    def prepare(line_number=1, archive_fails=False, include_checker=True):
        contents = {
            "example.py": "def entry():\n    pass\n",
            "docs/reference.md": f"[`def entry(`](../example.py#L{line_number})\n",
        }
        if include_checker:
            contents["scripts/check_doc_refs.py"] = (ROOT / "scripts/check_doc_refs.py").read_text()

        def run(arguments, **kwargs):
            if arguments[0] == "git":
                assert arguments[-3:] == ["archive", "--format=tar", "a" * 40]
                if archive_fails:
                    raise subprocess.CalledProcessError(1, arguments)
                with tarfile.open(fileobj=kwargs["stdout"], mode="w") as archive:
                    for name, content in contents.items():
                        data = content.encode()
                        entry = tarfile.TarInfo(name)
                        entry.size = len(data)
                        archive.addfile(entry, io.BytesIO(data))
                return subprocess.CompletedProcess(arguments, 0)
            return original_run(arguments, **kwargs)

        monkeypatch.setattr(checker.subprocess, "run", run)
        return working_source, index, requested

    return prepare


def test_committed_doc_refs_ignore_unrelated_worktree_and_index(snapshot_checker):
    working_source, index, requested = snapshot_checker()
    before = working_source.read_bytes(), index.read_bytes()
    assert checker.check_revision("pushed-tip") == 0
    assert requested == ["pushed-tip^{commit}"]
    assert (working_source.read_bytes(), index.read_bytes()) == before


def test_bad_pushed_reference_is_not_hidden_by_correct_worktree(snapshot_checker):
    working_source, index, _ = snapshot_checker(line_number=9)
    working_source.write_text("def entry():\n    pass\n")
    before = working_source.read_bytes(), index.read_bytes()
    assert checker.check_revision("pushed-tip") == 1
    assert (working_source.read_bytes(), index.read_bytes()) == before


@pytest.mark.parametrize("options", [{"archive_fails": True}, {"include_checker": False}])
def test_snapshot_failures_fail_closed(snapshot_checker, options):
    snapshot_checker(**options)
    assert checker.check_revision("pushed-tip") == 1


def test_revision_does_not_allow_worktree_rewrites(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["check_doc_refs.py", "--revision", "HEAD", "--fix"])
    with pytest.raises(SystemExit) as failure:
        checker.main()
    assert failure.value.code == 2
