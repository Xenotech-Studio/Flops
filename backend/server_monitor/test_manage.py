#!/usr/bin/env python3
"""Isolated, repeatable end-to-end tests for backend/server_monitor/manage.sh.

Runs against temporary git repositories, temporary install/unit/log directories,
and fake sudo/systemctl command shims on PATH. Production manage.sh keeps all
paths/service/lock constants hardcoded (zero env-var test switches); this suite
patches only the readonly constants in an isolated temp copy of manage.sh.

NEVER invokes real sudo, NEVER touches /opt, /etc/systemd/system, or /var/log,
and NEVER restarts any real systemd service.
"""

from __future__ import annotations

import datetime
import fcntl
import grp
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import TracebackType
from typing import Any

MONITOR_DIR = Path(__file__).resolve().parent
MANAGE_SH = MONITOR_DIR / "manage.sh"
HOST_MONITOR_PY = MONITOR_DIR / "host_health_monitor.py"
HOST_MONITOR_TEST_PY = MONITOR_DIR / "test_host_health_monitor.py"
HOST_UNIT_FILE = MONITOR_DIR / "host-health-monitor.service"


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _make_metrics_line(ts_offset_sec: int = 0) -> str:
    now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ts_offset_sec)
    ts_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_bj = now.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    return json.dumps(
        {
            "ts": ts_bj,
            "ts_utc": ts_utc,
            "mem_total_mib": 16000.0,
            "mem_avail_mib": 10000.0,
            "mem_used_mib": 6000.0,
            "mem_used_pct": 37.5,
        },
        separators=(",", ":"),
    )


def _render_fixture_unit(
    target_script: Path,
    log_dir: Path,
    *,
    user: str,
    group: str,
    protect_home: str = "yes",
) -> str:
    text = HOST_UNIT_FILE.read_text(encoding="utf-8")
    text = text.replace("User=ubuntu", f"User={user}", 1)
    text = text.replace("Group=adm", f"Group={group}", 1)
    text = text.replace("/opt/host-health-monitor/host_health_monitor.py", str(target_script))
    text = text.replace("/var/log/host-health-monitor", str(log_dir))
    text = text.replace("ProtectHome=yes", f"ProtectHome={protect_home}", 1)
    return text


def _make_patched_manage_sh(
    dst: Path,
    *,
    lock_dir: Path,
    target_dir: Path,
    unit_dir: Path,
    log_dir: Path,
) -> None:
    text = MANAGE_SH.read_text(encoding="utf-8")
    replacements = [
        ('readonly LOCK_DIR="/opt"', f'readonly LOCK_DIR="{lock_dir}"'),
        ('readonly TARGET_DIR="/opt/host-health-monitor"', f'readonly TARGET_DIR="{target_dir}"'),
        ('readonly UNIT_DIR="/etc/systemd/system"', f'readonly UNIT_DIR="{unit_dir}"'),
        ('readonly LOG_DIR="/var/log/host-health-monitor"', f'readonly LOG_DIR="{log_dir}"'),
        ('readonly VERIFY_TIMEOUT="15"', 'readonly VERIFY_TIMEOUT="2"'),
        ('readonly POLL_INTERVAL="0.5"', 'readonly POLL_INTERVAL="0.2"'),
        ('readonly STABLE_WAIT="2"', 'readonly STABLE_WAIT="0.3"'),
    ]
    for old, new in replacements:
        if old not in text:
            raise AssertionError(f"expected constant line not found in manage.sh: {old}")
        text = text.replace(old, new, 1)
    dst.write_text(text, encoding="utf-8")
    os.chmod(dst, 0o755)


class _IsolatedEnv:
    """Context manager providing an isolated temp git repo, paths, and shims."""

    def __init__(self, *, preinstalled: bool = True) -> None:
        self.preinstalled = preinstalled
        self._td = tempfile.TemporaryDirectory(prefix="test-server-monitor-manage-")
        self.root = Path(self._td.name)
        self.repo = self.root / "repo"
        self.lock_dir = self.root / "opt"
        self.target_dir = self.lock_dir / "host-health-monitor"
        self.target_script = self.target_dir / "host_health_monitor.py"
        self.unit_dir = self.root / "etc" / "systemd" / "system"
        self.unit_path = self.unit_dir / "host-health-monitor.service"
        self.dropin_dir = self.unit_dir / "host-health-monitor.service.d"
        self.wants_dir = self.unit_dir / "multi-user.target.wants"
        self.wants_link = self.wants_dir / "host-health-monitor.service"
        self.log_dir = self.root / "var" / "log" / "host-health-monitor"
        self.metrics_file = self.log_dir / "metrics.jsonl"
        self.shim_bin = self.root / "bin"
        self.state_dir = self.root / "state"
        self.sudo_log = self.state_dir / "sudo.log"
        self.systemctl_state = self.state_dir / "svc.json"

        self.cur_user = pwd.getpwuid(os.getuid()).pw_name
        self.cur_group = grp.getgrgid(os.getgid()).gr_name

        self.commit_v1 = ""
        self.commit_v2 = ""
        self.commit_broken_test = ""
        self.commit_bad_user = ""
        self.commit_no_protect_home = ""
        self.v1_bytes = b""
        self.v2_bytes = b""
        self.unit_bytes = b""
        self.initial_metrics_line = ""

    def __enter__(self) -> _IsolatedEnv:
        for d in (self.repo, self.lock_dir, self.unit_dir, self.wants_dir, self.shim_bin, self.state_dir):
            d.mkdir(parents=True, exist_ok=True)

        _git(self.repo, "init", "-b", "master")
        _git(self.repo, "config", "user.name", "Test Operator")
        _git(self.repo, "config", "user.email", "test@example.local")

        sm = self.repo / "backend" / "server_monitor"
        sm.mkdir(parents=True)
        shutil.copy2(HOST_MONITOR_PY, sm / "host_health_monitor.py")
        shutil.copy2(HOST_MONITOR_TEST_PY, sm / "test_host_health_monitor.py")
        unit_text = _render_fixture_unit(
            self.target_script,
            self.log_dir,
            user=self.cur_user,
            group=self.cur_group,
        )
        (sm / "host-health-monitor.service").write_text(unit_text, encoding="utf-8")
        _make_patched_manage_sh(
            sm / "manage.sh",
            lock_dir=self.lock_dir,
            target_dir=self.target_dir,
            unit_dir=self.unit_dir,
            log_dir=self.log_dir,
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "v1")
        self.commit_v1 = _git(self.repo, "rev-parse", "HEAD")
        self.v1_bytes = (sm / "host_health_monitor.py").read_bytes()
        self.unit_bytes = (sm / "host-health-monitor.service").read_bytes()

        # v2 commit: valid change in monitor script
        (sm / "host_health_monitor.py").write_bytes(self.v1_bytes + b"\n# v2 marker\n")
        _git(self.repo, "add", "backend/server_monitor/host_health_monitor.py")
        _git(self.repo, "commit", "-m", "v2")
        self.commit_v2 = _git(self.repo, "rev-parse", "HEAD")
        self.v2_bytes = (sm / "host_health_monitor.py").read_bytes()

        # broken_test commit
        orig_test = (sm / "test_host_health_monitor.py").read_text(encoding="utf-8")
        (sm / "test_host_health_monitor.py").write_text(
            orig_test + "\nclass BrokenTest(unittest.TestCase):\n    def test_fail(self) -> None:\n        self.fail('boom')\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "backend/server_monitor/test_host_health_monitor.py")
        _git(self.repo, "commit", "-m", "broken test")
        self.commit_broken_test = _git(self.repo, "rev-parse", "HEAD")

        # bad_user commit (based on v1)
        _git(self.repo, "checkout", "-B", "bad-user", self.commit_v1)
        bad_user_unit = _render_fixture_unit(
            self.target_script,
            self.log_dir,
            user="no_such_flops_user_xyz",
            group=self.cur_group,
        )
        (sm / "host-health-monitor.service").write_text(bad_user_unit, encoding="utf-8")
        _git(self.repo, "add", "backend/server_monitor/host-health-monitor.service")
        _git(self.repo, "commit", "-m", "bad user")
        self.commit_bad_user = _git(self.repo, "rev-parse", "HEAD")

        # no_protect_home commit (based on v1)
        _git(self.repo, "checkout", "-B", "no-protect-home", self.commit_v1)
        no_ph_unit = _render_fixture_unit(
            self.target_script,
            self.log_dir,
            user=self.cur_user,
            group=self.cur_group,
            protect_home="no",
        )
        (sm / "host-health-monitor.service").write_text(no_ph_unit, encoding="utf-8")
        _git(self.repo, "add", "backend/server_monitor/host-health-monitor.service")
        _git(self.repo, "commit", "-m", "no protect home")
        self.commit_no_protect_home = _git(self.repo, "rev-parse", "HEAD")

        # Leave HEAD at v2
        _git(self.repo, "checkout", "-B", "master", self.commit_v2)

        if self.preinstalled:
            self.target_dir.mkdir(parents=True, exist_ok=True)
            self.target_script.write_bytes(self.v1_bytes)
            os.chmod(self.target_script, 0o755)
            self.unit_path.write_bytes(self.unit_bytes)
            os.chmod(self.unit_path, 0o644)
            os.symlink(self.unit_path, self.wants_link)
            self.seed_logs()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for d in (self.lock_dir, self.target_dir, self.unit_dir, self.log_dir):
            if d.exists() and not d.is_symlink():
                os.chmod(d, 0o755)
        self._td.cleanup()

    def seed_logs(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.initial_metrics_line = _make_metrics_line(ts_offset_sec=-60)
        self.metrics_file.write_text(self.initial_metrics_line + "\n", encoding="utf-8")

    def write_shims(
        self,
        *,
        forbid_sudo: bool = False,
        fail_sudo_n: bool = False,
        scenario: str = "healthy",
        state_overrides: dict[str, Any] | None = None,
    ) -> None:
        if self.preinstalled:
            init_state: dict[str, Any] = {
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
                "MainPID": 1001,
                "ExecMainStartTimestampMonotonic": 100000,
                "NRestarts": 0,
                "FragmentPath": str(self.unit_path),
                "DropInPaths": "",
                "UnitFileState": "enabled",
                "op_count": 0,
                "show_count_since_op": 0,
                "scenario": scenario,
            }
        else:
            init_state = {
                "LoadState": "not-found",
                "ActiveState": "inactive",
                "SubState": "dead",
                "MainPID": 0,
                "ExecMainStartTimestampMonotonic": 0,
                "NRestarts": 0,
                "FragmentPath": "",
                "DropInPaths": "",
                "UnitFileState": "",
                "op_count": 0,
                "show_count_since_op": 0,
                "scenario": scenario,
            }
        if state_overrides:
            init_state.update(state_overrides)
        self.systemctl_state.write_text(json.dumps(init_state), encoding="utf-8")

        sudo_path = self.shim_bin / "sudo"
        if forbid_sudo:
            sudo_script = textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import sys
                with open({str(self.sudo_log)!r}, "a", encoding="utf-8") as f:
                    f.write("FORBIDDEN_SUDO: " + " ".join(sys.argv[1:]) + "\\n")
                sys.stderr.write("TEST ERROR: sudo must not be called in this scenario\\n")
                sys.exit(99)
                """
            )
        else:
            sudo_script = textwrap.dedent(
                f"""\
                #!/usr/bin/env python3
                import subprocess, sys
                args = sys.argv[1:]
                with open({str(self.sudo_log)!r}, "a", encoding="utf-8") as f:
                    f.write(" ".join(args) + "\\n")
                # Reject generic pre-auth (-v / -n -v), matching narrow per-command sudoers.
                if "-v" in args:
                    sys.stderr.write("sudo: a password is required\\n")
                    sys.exit(1)
                # Require non-interactive -n on every privileged command.
                if len(args) < 2 or args[0] != "-n":
                    sys.stderr.write(f"TEST ERROR: sudo must be called with -n <cmd>, got: {{args}}\\n")
                    sys.exit(97)
                if {fail_sudo_n!r}:
                    sys.stderr.write("sudo: a password is required\\n")
                    sys.exit(1)
                cmd, rest = args[1], args[2:]
                if cmd == "install":
                    filtered = []
                    i = 0
                    while i < len(rest):
                        if rest[i] in ("-o", "-g") and i + 1 < len(rest):
                            i += 2
                        else:
                            filtered.append(rest[i])
                            i += 1
                    sys.exit(subprocess.call(["/usr/bin/install", *filtered]))
                if cmd == "mktemp":
                    sys.exit(subprocess.call(["/usr/bin/mktemp", *rest]))
                if cmd == "mv":
                    sys.exit(subprocess.call(["/bin/mv", *rest]))
                if cmd == "rm":
                    sys.exit(subprocess.call(["/bin/rm", *rest]))
                if cmd == "rmdir":
                    sys.exit(subprocess.call(["/bin/rmdir", *rest]))
                if cmd == "systemctl":
                    sys.exit(subprocess.call([{str(self.shim_bin / "systemctl")!r}, *rest]))
                sys.stderr.write(f"Unexpected sudo command in test: {{args}}\\n")
                sys.exit(98)
                """
            )
        sudo_path.write_text(sudo_script, encoding="utf-8")
        os.chmod(sudo_path, 0o755)

        systemctl_path = self.shim_bin / "systemctl"
        systemctl_script = textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import datetime, json, os, sys
            from pathlib import Path

            state_path = Path({str(self.systemctl_state)!r})
            metrics_path = Path({str(self.metrics_file)!r})
            unit_path = Path({str(self.unit_path)!r})
            wants_link = Path({str(self.wants_link)!r})
            st = json.loads(state_path.read_text(encoding="utf-8"))
            args = sys.argv[1:]

            def append_sample():
                metrics_path.parent.mkdir(parents=True, exist_ok=True)
                now = datetime.datetime.now(datetime.timezone.utc)
                rec = {{
                    "ts": now.astimezone(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"),
                    "ts_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "mem_total_mib": 16000.0,
                    "mem_avail_mib": 11000.0,
                    "mem_used_mib": 5000.0,
                    "mem_used_pct": 31.25,
                }}
                with metrics_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, separators=(",", ":")) + "\\n")

            if args and args[0] == "show":
                sc = st["scenario"]
                if st["op_count"] == 1:
                    st["show_count_since_op"] += 1
                    if sc == "pid_flip_rollback" and st["show_count_since_op"] >= 2:
                        st["MainPID"] = 2099
                        st["ExecMainStartTimestampMonotonic"] = 200099
                        st["NRestarts"] = 1
                    elif sc == "crash_failed_rollback":
                        st["ActiveState"] = "failed"
                        st["SubState"] = "failed"
                        st["MainPID"] = 0
                state_path.write_text(json.dumps(st), encoding="utf-8")
                keys = (
                    "LoadState", "ActiveState", "SubState", "MainPID",
                    "ExecMainStartTimestampMonotonic", "NRestarts",
                    "FragmentPath", "DropInPaths", "UnitFileState",
                )
                for k in keys:
                    print(f"{{k}}={{st.get(k, '')}}")
                sys.exit(0)

            if args == ["daemon-reload"]:
                if unit_path.exists():
                    st["LoadState"] = "loaded"
                    st["FragmentPath"] = str(unit_path)
                else:
                    st["LoadState"] = "not-found"
                    st["FragmentPath"] = ""
                    st["UnitFileState"] = ""
                state_path.write_text(json.dumps(st), encoding="utf-8")
                sys.exit(0)

            if args == ["reset-failed", "host-health-monitor.service"]:
                if st.get("ActiveState") == "failed":
                    st["ActiveState"] = "inactive"
                    st["SubState"] = "dead"
                    st["MainPID"] = 0
                state_path.write_text(json.dumps(st), encoding="utf-8")
                sys.exit(0)

            if args == ["enable", "--now", "host-health-monitor.service"]:
                st["op_count"] += 1
                st["show_count_since_op"] = 0
                wants_link.parent.mkdir(parents=True, exist_ok=True)
                if not wants_link.exists() and not wants_link.is_symlink():
                    os.symlink(unit_path, wants_link)
                st["LoadState"] = "loaded"
                st["FragmentPath"] = str(unit_path)
                st["UnitFileState"] = "enabled"
                st["ActiveState"] = "active"
                st["SubState"] = "running"
                st["NRestarts"] = 0
                st["MainPID"] = 3000 + st["op_count"] * 10
                st["ExecMainStartTimestampMonotonic"] = 300000 + st["op_count"] * 100
                state_path.write_text(json.dumps(st), encoding="utf-8")
                if st["scenario"] not in ("crash_failed_rollback", "no_sample_rollback"):
                    append_sample()
                sys.exit(0)

            if args == ["disable", "--now", "host-health-monitor.service"]:
                if wants_link.is_symlink() or wants_link.exists():
                    wants_link.unlink()
                st["ActiveState"] = "inactive"
                st["SubState"] = "dead"
                st["MainPID"] = 0
                st["UnitFileState"] = "disabled"
                state_path.write_text(json.dumps(st), encoding="utf-8")
                sys.exit(0)

            if args == ["restart", "host-health-monitor.service"]:
                st["op_count"] += 1
                st["show_count_since_op"] = 0
                sc = st["scenario"]
                oc = st["op_count"]
                if sc == "restart_cmd_fail_rollback" and oc == 1:
                    state_path.write_text(json.dumps(st), encoding="utf-8")
                    sys.stderr.write("simulated systemctl restart failure\\n")
                    sys.exit(1)
                st["ActiveState"] = "active"
                st["SubState"] = "running"
                st["NRestarts"] = 0
                st["MainPID"] = 2000 + oc * 10
                st["ExecMainStartTimestampMonotonic"] = 200000 + oc * 100
                state_path.write_text(json.dumps(st), encoding="utf-8")
                if sc in ("no_sample_rollback", "crash_failed_rollback") and oc == 1:
                    pass
                else:
                    append_sample()
                sys.exit(0)

            sys.stderr.write(f"Unexpected systemctl call: {{args}}\\n")
            sys.exit(96)
            """
        )
        systemctl_path.write_text(systemctl_script, encoding="utf-8")
        os.chmod(systemctl_path, 0o755)

    def run_manage(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.shim_bin}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)
        script = self.repo / "backend" / "server_monitor" / "manage.sh"
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def sudo_calls(self) -> list[str]:
        if not self.sudo_log.exists():
            return []
        return self.sudo_log.read_text(encoding="utf-8").splitlines()


class TestManageSh(unittest.TestCase):
    def test_01_production_script_hardening(self) -> None:
        src = MANAGE_SH.read_text(encoding="utf-8")
        self.assertNotIn("SERVER_MONITOR_", src)
        self.assertNotIn("LOCK_FILE", src)
        self.assertNotIn("XDG_RUNTIME_DIR", src)
        self.assertNotIn("TMPDIR", src)
        self.assertIn('readonly LOCK_DIR="/opt"', src)
        self.assertIn('exec 9<"$LOCK_DIR"', src)
        self.assertFalse((MONITOR_DIR / "update.sh").exists(), "legacy update.sh must not exist")

    def test_02_cli_argument_validation(self) -> None:
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=True)
            for bad_args in (
                (),
                ("bogus",),
                ("install", "--force"),
                ("uninstall", "--force"),
                ("uninstall", "HEAD"),
                ("update", "--unknown-flag"),
            ):
                res = env.run_manage(*bad_args)
                self.assertEqual(res.returncode, 2, f"expected exit 2 for {bad_args}, got {res.returncode}")
            self.assertEqual(env.sudo_calls(), [])

    def test_03_malicious_env_vars_ignored(self) -> None:
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=False)
            poison_env = {
                "SERVER_MONITOR_TARGET": "/etc/passwd",
                "SERVER_MONITOR_SERVICE": "sshd.service",
                "SERVER_MONITOR_PYTHON": "/bin/false",
                "SERVER_MONITOR_REPO_ROOT": "/nonexistent",
                "SERVER_MONITOR_LOG_DIR": "/nonexistent",
                "SERVER_MONITOR_LOCK_FILE": "/tmp/evil.lock",
                "TMPDIR": "/nonexistent",
            }
            res = env.run_manage("update", env.commit_v2, extra_env=poison_env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(env.target_script.read_bytes(), env.v2_bytes)
            calls = env.sudo_calls()
            self.assertEqual(
                [c for c in calls if "systemctl" in c],
                ["-n systemctl restart host-health-monitor.service"],
            )
            self.assertTrue(all("/etc/passwd" not in c for c in calls))

    def test_04_install_dry_run_and_fresh_install_with_preserved_logs(self) -> None:
        with _IsolatedEnv(preinstalled=False) as env:
            env.seed_logs()
            env.write_shims(forbid_sudo=True)
            dry = env.run_manage("install", "--dry-run", env.commit_v1)
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("[dry-run]", dry.stdout)
            self.assertEqual(env.sudo_calls(), [])
            self.assertFalse(env.target_dir.exists())
            self.assertFalse(env.unit_path.exists())

            env.write_shims(forbid_sudo=False)
            res = env.run_manage("install", env.commit_v1)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("completed successfully", res.stdout)
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)
            self.assertEqual(stat.S_IMODE(env.target_script.stat().st_mode), 0o755)
            self.assertEqual(env.unit_path.read_bytes(), env.unit_bytes)
            self.assertEqual(stat.S_IMODE(env.unit_path.stat().st_mode), 0o644)
            self.assertTrue(env.wants_link.is_symlink())
            lines = env.metrics_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], env.initial_metrics_line)
            self.assertGreaterEqual(len(lines), 2)

    def test_05_install_refuses_existing_partial_and_dropins(self) -> None:
        # Case A: partial install (target_dir already exists)
        with _IsolatedEnv(preinstalled=False) as env:
            env.target_dir.mkdir(parents=True)
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("refusing to overwrite", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case B: drop-in directory exists
        with _IsolatedEnv(preinstalled=False) as env:
            env.dropin_dir.mkdir(parents=True)
            (env.dropin_dir / "override.conf").write_text("[Service]\nNice=10\n", encoding="utf-8")
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("drop-in", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case C: existing unit file
        with _IsolatedEnv(preinstalled=False) as env:
            env.unit_path.write_text("[Unit]\nDescription=existing\n", encoding="utf-8")
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("existing unit file", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case D: systemd reports existing DropInPaths / loaded third-party unit
        with _IsolatedEnv(preinstalled=False) as env:
            env.write_shims(
                forbid_sudo=True,
                state_overrides={"LoadState": "loaded", "FragmentPath": "/lib/systemd/system/host-health-monitor.service"},
            )
            res = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("systemd already knows unit", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

    def test_06_install_refuses_bad_account_or_unit_config(self) -> None:
        with _IsolatedEnv(preinstalled=False) as env:
            env.write_shims(forbid_sudo=True)
            r1 = env.run_manage("install", env.commit_bad_user)
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("does not exist on this host", r1.stderr)
            self.assertEqual(env.sudo_calls(), [])

            r2 = env.run_manage("install", env.commit_no_protect_home)
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("ProtectHome=yes", r2.stderr)
            self.assertEqual(env.sudo_calls(), [])

    def test_07_install_rollback_on_failure_preserves_logs(self) -> None:
        with _IsolatedEnv(preinstalled=False) as env:
            env.seed_logs()
            env.write_shims(forbid_sudo=False, scenario="crash_failed_rollback")
            res = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Install rollback finished", res.stderr)
            # Newly created artifacts rolled back cleanly
            self.assertFalse(env.unit_path.exists())
            self.assertFalse(env.wants_link.exists())
            self.assertFalse(env.target_script.exists())
            self.assertFalse(env.target_dir.exists())
            # Preserved logs untouched
            self.assertTrue(env.log_dir.is_dir())
            self.assertEqual(env.metrics_file.read_text(encoding="utf-8").splitlines(), [env.initial_metrics_line])

    def test_08_update_identical_default_and_unhealthy(self) -> None:
        # Healthy identical -> skip without sudo
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("update", env.commit_v1)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Skipping install and restart", res.stdout)
            self.assertEqual(env.sudo_calls(), [])

        # Unhealthy identical -> explicit error without sudo
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(
                forbid_sudo=True,
                state_overrides={"ActiveState": "failed", "SubState": "failed", "MainPID": 0},
            )
            res = env.run_manage("update", env.commit_v1)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("NOT healthy", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

    def test_09_update_force_reinstalls_restarts_and_verifies_identical_bytes(self) -> None:
        with _IsolatedEnv(preinstalled=True) as env:
            # --dry-run --force -> no sudo, reports forced action
            env.write_shims(forbid_sudo=True)
            dry = env.run_manage("update", "--dry-run", "--force", env.commit_v1)
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("--force requested", dry.stdout)
            self.assertEqual(env.sudo_calls(), [])

            # Real update --force on identical bytes -> installs, restarts only service, verifies new PID & sample
            env.write_shims(forbid_sudo=False)
            res = env.run_manage("update", "--force", env.commit_v1)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("completed successfully", res.stdout)
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)
            calls = env.sudo_calls()
            self.assertTrue(any("-n install -o root -g root -m 0755" in c for c in calls), calls)
            self.assertEqual(
                [c for c in calls if "systemctl" in c],
                ["-n systemctl restart host-health-monitor.service"],
            )
            self.assertTrue(all("daemon-reload" not in c for c in calls))
            # Unit file untouched
            self.assertEqual(env.unit_path.read_bytes(), env.unit_bytes)
            # New sample recorded while keeping old log line
            lines = env.metrics_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], env.initial_metrics_line)
            self.assertGreaterEqual(len(lines), 2)

    def test_10_update_broken_tests_and_rollbacks(self) -> None:
        # Broken unit test aborts before sudo
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("update", env.commit_broken_test)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unit tests failed", res.stderr)
            self.assertEqual(env.sudo_calls(), [])
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)

        # Rollback on PID flip, missing sample, and restart command failure
        for scenario in ("pid_flip_rollback", "no_sample_rollback", "restart_cmd_fail_rollback"):
            with self.subTest(scenario=scenario):
                with _IsolatedEnv(preinstalled=True) as env:
                    env.write_shims(forbid_sudo=False, scenario=scenario)
                    res = env.run_manage("update", env.commit_v2)
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("Rollback succeeded", res.stderr)
                    self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)

    def test_11_uninstall_dry_run_exact_removal_and_log_preservation(self) -> None:
        # Case A: extra non-managed file in TARGET_DIR is preserved (non-recursive!)
        with _IsolatedEnv(preinstalled=True) as env:
            extra_file = env.target_dir / "keep_me.txt"
            extra_file.write_text("user data\n", encoding="utf-8")

            env.write_shims(forbid_sudo=True)
            dry = env.run_manage("uninstall", "--dry-run")
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("[dry-run]", dry.stdout)
            self.assertEqual(env.sudo_calls(), [])

            env.write_shims(forbid_sudo=False)
            res = env.run_manage("uninstall")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("Uninstall completed and verified", res.stdout)
            self.assertFalse(env.unit_path.exists())
            self.assertFalse(env.wants_link.exists())
            self.assertFalse(env.target_script.exists())
            # Non-managed file & logs preserved
            self.assertTrue(extra_file.exists())
            self.assertEqual(extra_file.read_text(encoding="utf-8"), "user data\n")
            self.assertTrue(env.log_dir.is_dir())
            self.assertEqual(env.metrics_file.read_text(encoding="utf-8").splitlines(), [env.initial_metrics_line])

        # Case B: empty TARGET_DIR removed non-recursively via rmdir, logs preserved
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=False)
            res = env.run_manage("uninstall")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(env.target_dir.exists())
            self.assertFalse(env.unit_path.exists())
            self.assertTrue(env.log_dir.is_dir())
            self.assertEqual(env.metrics_file.read_text(encoding="utf-8").splitlines(), [env.initial_metrics_line])

    def test_12_uninstall_refuses_third_party_unit_and_overrides(self) -> None:
        # Case A: drop-in directory exists
        with _IsolatedEnv(preinstalled=True) as env:
            env.dropin_dir.mkdir(parents=True)
            (env.dropin_dir / "override.conf").write_text("[Service]\nNice=10\n", encoding="utf-8")
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("uninstall")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("drop-in", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case B: systemd DropInPaths non-empty
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(
                forbid_sudo=True,
                state_overrides={"DropInPaths": "/run/systemd/system/host-health-monitor.service.d/override.conf"},
            )
            res = env.run_manage("uninstall")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("drop-in", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case C: third-party unit in /lib/systemd/system
        with _IsolatedEnv(preinstalled=False) as env:
            env.write_shims(
                forbid_sudo=True,
                state_overrides={"LoadState": "loaded", "FragmentPath": "/lib/systemd/system/host-health-monitor.service"},
            )
            res = env.run_manage("uninstall")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("third-party unit", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case D: unit at UNIT_PATH belongs to a third-party daemon
        with _IsolatedEnv(preinstalled=True) as env:
            env.unit_path.write_text(
                "[Unit]\nDescription=Other\n[Service]\nExecStart=/usr/bin/other-daemon\n",
                encoding="utf-8",
            )
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("uninstall")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("does not match managed", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

        # Case E: UNIT_PATH is a symlink (e.g. masked to /dev/null)
        with _IsolatedEnv(preinstalled=True) as env:
            env.unit_path.unlink()
            os.symlink("/dev/null", env.unit_path)
            env.write_shims(forbid_sudo=True)
            res = env.run_manage("uninstall")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("not a regular readable file", res.stderr)
            self.assertEqual(env.sudo_calls(), [])

    def test_13_shared_readonly_lock_blocks_all_three_commands(self) -> None:
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=True)
            os.chmod(env.lock_dir, 0o555)
            lock_fd = os.open(env.lock_dir, os.O_RDONLY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    for argv in (
                        ("install", env.commit_v1),
                        ("update", env.commit_v2),
                        ("uninstall",),
                    ):
                        res = env.run_manage(*argv)
                        self.assertNotEqual(res.returncode, 0, f"expected lock contention for {argv}")
                        self.assertIn("already running", res.stderr)
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
            self.assertEqual(env.sudo_calls(), [])
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)

    def test_14_no_generic_sudo_v_preauth_regression(self) -> None:
        """Prevent reintroducing sudo -v / sudo -n -v or interactive sudo calls."""
        # 1. Static check of every executable sudo invocation in manage.sh
        #    (skipping heredocs, comments, and log/err/die prose).
        src_lines = MANAGE_SH.read_text(encoding="utf-8").splitlines()
        sudo_cmd_lines: list[str] = []
        heredoc_end: str | None = None
        for lineno, line in enumerate(src_lines, start=1):
            stripped = line.strip()
            if heredoc_end is not None:
                if stripped == heredoc_end:
                    heredoc_end = None
                continue
            hd_match = re.search(r"<<-?\s*'([A-Za-z0-9_]+)'", stripped)
            if hd_match:
                heredoc_end = hd_match.group(1)
                continue
            if not stripped or stripped.startswith("#"):
                continue
            # Strip prose arguments of log/err/die while preserving command substitutions like $(sudo ...).
            code_only = re.sub(r'\b(?:log|err|die)\s+"[^"]*"', "", stripped)
            if re.search(r"\bsudo\b", code_only) and "command -v sudo" not in code_only:
                sudo_cmd_lines.append(f"L{lineno}: {stripped}")
                self.assertIsNone(
                    re.search(r"\bsudo\s+(-n\s+)?-v\b", code_only),
                    f"generic sudo -v pre-auth forbidden at L{lineno}: {stripped}",
                )
                self.assertIsNotNone(
                    re.search(r"\bsudo\s+-n\s+", code_only),
                    f"privileged sudo call must use -n at L{lineno}: {stripped}",
                )
        self.assertGreaterEqual(len(sudo_cmd_lines), 15)

        # 2. Behavioral check across full install -> update --force -> uninstall lifecycle
        #    using the strict shim that rejects -v and any non-'-n' sudo invocation.
        with _IsolatedEnv(preinstalled=False) as env:
            env.write_shims(forbid_sudo=False)
            r_inst = env.run_manage("install", env.commit_v1)
            self.assertEqual(r_inst.returncode, 0, r_inst.stdout + r_inst.stderr)

            r_upd = env.run_manage("update", "--force", env.commit_v1)
            self.assertEqual(r_upd.returncode, 0, r_upd.stdout + r_upd.stderr)

            r_uninst = env.run_manage("uninstall")
            self.assertEqual(r_uninst.returncode, 0, r_uninst.stdout + r_uninst.stderr)

            calls = env.sudo_calls()
            self.assertGreater(len(calls), 0)
            for call in calls:
                self.assertTrue(call.startswith("-n "), f"sudo call missing -n: {call}")
                self.assertNotIn("-v", call.split(), f"generic pre-auth call forbidden: {call}")

    def test_15_sudo_n_failure_fails_fast_without_corrupting_target(self) -> None:
        """When sudo -n fails (password required / denied), fail fast and leave state intact."""
        with _IsolatedEnv(preinstalled=True) as env:
            env.write_shims(forbid_sudo=False, fail_sudo_n=True)

            r_upd = env.run_manage("update", "--force", env.commit_v1)
            self.assertNotEqual(r_upd.returncode, 0)
            self.assertIn("sudo -v", r_upd.stderr)
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)
            self.assertEqual(env.unit_path.read_bytes(), env.unit_bytes)

            r_uninst = env.run_manage("uninstall")
            self.assertNotEqual(r_uninst.returncode, 0)
            self.assertIn("sudo -v", r_uninst.stderr)
            self.assertEqual(env.target_script.read_bytes(), env.v1_bytes)
            self.assertEqual(env.unit_path.read_bytes(), env.unit_bytes)

        with _IsolatedEnv(preinstalled=False) as env:
            env.write_shims(forbid_sudo=False, fail_sudo_n=True)
            r_inst = env.run_manage("install", env.commit_v1)
            self.assertNotEqual(r_inst.returncode, 0)
            self.assertIn("sudo -v", r_inst.stderr)
            self.assertFalse(env.target_dir.exists())
            self.assertFalse(env.unit_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
