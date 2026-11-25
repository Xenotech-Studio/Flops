"""Exercise the shipped shell installer against local archives, without network."""
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

TEMPLATE = Path(__file__).resolve().parents[1] / "subsystems/releasing_system/templates/cli_install.sh"
ROOT = "flops-headless-darwin-arm64"


def _archive(path, *, apple_double=False, bad_link=None, missing_entry=False):
    with tarfile.open(path, "w:gz") as tar:
        def file(name, body, mode=0o644):
            data = body.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))
        if apple_double:
            file("._" + ROOT, "metadata")
            file("__MACOSX/._" + ROOT, "metadata")
        if not missing_entry:
            file(ROOT + "/bin/flops", "#!/bin/sh\necho isolated-cli-ok\n", 0o755)
        file(ROOT + "/bin/runtime/Python.framework/Python", "python-body")
        link = tarfile.TarInfo(ROOT + "/bin/runtime/Python")
        link.type = tarfile.SYMTYPE
        link.linkname = bad_link or "Python.framework/Python"
        tar.addfile(link)


def _run(tmp_path, archive, channel="--stable", version="9.9.9", script=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    commands = tmp_path / "commands"
    commands.mkdir(exist_ok=True)
    curl = commands / "curl"
    curl.write_text("""#!/usr/bin/env python3
import json, os, shutil, sys
args = sys.argv[1:]
with open(os.environ['REQUEST_LOG'], 'a') as log:
    log.write(' '.join(args) + '\\n')
if '-o' in args:
    shutil.copyfile(os.environ['TEST_ARCHIVE'], args[args.index('-o') + 1])
else:
    print(json.dumps({'archive_ext': 'tar.gz', 'version': os.environ['TEST_VERSION']}))
""")
    curl.chmod(0o755)
    uname = commands / "uname"
    uname.write_text('#!/bin/sh\ncase "$1" in -s) echo Darwin;; -m) echo arm64;; esac\n')
    uname.chmod(0o755)
    env = {**os.environ, "HOME": str(home), "PATH": str(commands) + os.pathsep + os.environ["PATH"],
           "SHELL": "/bin/zsh", "ZDOTDIR": str(home), "TEST_ARCHIVE": str(archive),
           "TEST_VERSION": version, "REQUEST_LOG": str(tmp_path / "requests"),
           # Preserve dependency search paths when HOME hides the user site;
           # subprocesses still load the inherited database isolation bootstrap.
           "PYTHONPATH": os.pathsep.join([os.environ.get("PYTHONPATH", ""), *sys.path])}
    script = script or TEMPLATE.read_text().replace("%%API_BASE%%", "https://installer.invalid")
    return subprocess.run(["bash", "-s", "--", channel], input=script, text=True, errors="replace", capture_output=True, env=env, timeout=30)


@pytest.mark.parametrize("apple_double", [False, True])
@pytest.mark.parametrize("channel", ["--stable", "--beta"])
def test_install_and_reinstall_preserve_existing_versions(tmp_path, apple_double, channel):
    archive = tmp_path / "bundle.tar.gz"
    _archive(archive, apple_double=apple_double)
    first = _run(tmp_path, archive, channel)
    assert first.returncode == 0, first.stderr
    entry = tmp_path / "home/.local/bin/flops"
    original = entry.resolve()
    assert subprocess.check_output([str(entry)], text=True).strip() == "isolated-cli-ok"
    second = _run(tmp_path, archive, channel)
    assert second.returncode == 0, second.stderr
    assert original.exists() and entry.resolve() != original
    rc = (tmp_path / "home/.zshrc").read_text()
    assert rc.count("# flops-cli PATH") == 1
    requests = (tmp_path / "requests").read_text()
    assert ("meta-beta/" if channel == "--beta" else "meta/") in requests


@pytest.mark.parametrize("bad_link", ["/private/tmp/builder/Python", "../../../../outside", "missing", "Python"])
def test_bad_bundle_cannot_replace_working_install(tmp_path, bad_link):
    archive = tmp_path / "bundle.tar.gz"
    _archive(archive)
    assert _run(tmp_path, archive).returncode == 0
    entry = tmp_path / "home/.local/bin/flops"
    original = entry.resolve()
    _archive(archive, bad_link=bad_link)
    result = _run(tmp_path, archive)
    assert result.returncode != 0
    assert entry.resolve() == original and original.exists()


def test_missing_entry_and_invalid_version_are_rejected(tmp_path):
    archive = tmp_path / "bundle.tar.gz"
    _archive(archive, missing_entry=True)
    assert _run(tmp_path, archive).returncode != 0
    _archive(archive)
    assert _run(tmp_path, archive, version="../../outside").returncode != 0
    assert not (tmp_path / "home/.local/bin/flops").exists()


def test_pinned_installer_uses_same_safe_extraction(tmp_path):
    from subsystems.releasing_system.cli import _install_bash_script_pinned
    archive = tmp_path / "bundle.tar.gz"
    _archive(archive, apple_double=True)
    script = _install_bash_script_pinned("https://installer.invalid", "9.9.9", "darwin-arm64", "bundle.tar.gz", "tar.gz")
    result = _run(tmp_path, archive, script=script)
    assert result.returncode == 0, result.stderr
    entry = tmp_path / "home/.local/bin/flops"
    original = entry.resolve()
    assert subprocess.check_output([str(entry)], text=True).strip() == "isolated-cli-ok"
    _archive(archive, bad_link="/private/tmp/build/Python")
    assert _run(tmp_path, archive, script=script).returncode != 0
    assert entry.resolve() == original
