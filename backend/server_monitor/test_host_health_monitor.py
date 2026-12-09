#!/usr/bin/env python3
"""Isolated tests for host_health_monitor.py.

Tests all core behaviors without allocating host memory or touching production paths:
1. Normal sampling (MemAvailable calculation, Swap, CPU delta, load, PSI, root disk).
2. High-memory snapshot triggering (>= 85% via mock /proc).
3. Snapshot rate limiting / cooldown during sustained high memory.
4. Safe process role classification (VS Code server/extensions) and strict non-leakage
   of cmdline secrets, tokens, URLs, inline scripts, and environment variables.
5. Local log file permissions (0750 dir, 0640 file) and strict total size cap via rotation.
6. Independent one-shot live /proc low-threshold test (no memory pressure induced).
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_health_monitor as mon


def create_mock_proc(
    base: Path,
    mem_total_kb: int,
    mem_avail_kb: int,
    swap_total_kb: int = 4194304,
    swap_free_kb: int = 3145728,
    cpu_line: str = "cpu  1000 0 500 8000 500 0 0 0 0 0",
    psi_some: str = "some avg10=1.25 avg60=0.50 avg300=0.10 total=123456",
    psi_full: str = "full avg10=0.20 avg60=0.05 avg300=0.01 total=23456",
    procs: list[tuple[int, int, str, int, list[str]]] | None = None,
) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / "meminfo").write_text(
        f"MemTotal:       {mem_total_kb} kB\n"
        f"MemFree:        {mem_avail_kb // 2} kB\n"
        f"MemAvailable:   {mem_avail_kb} kB\n"
        f"SwapTotal:      {swap_total_kb} kB\n"
        f"SwapFree:       {swap_free_kb} kB\n",
        encoding="utf-8",
    )
    (base / "stat").write_text(cpu_line + "\n", encoding="utf-8")
    (base / "loadavg").write_text("1.23 0.98 0.77 2/450 12345\n", encoding="utf-8")
    pressure_dir = base / "pressure"
    pressure_dir.mkdir(exist_ok=True)
    (pressure_dir / "memory").write_text(psi_some + "\n" + psi_full + "\n", encoding="utf-8")

    if procs is not None:
        for pid, ppid, comm, rss_kb, cmdline in procs:
            pdir = base / str(pid)
            pdir.mkdir(exist_ok=True)
            (pdir / "status").write_text(
                f"Name:\t{comm}\nPPid:\t{ppid}\nVmRSS:\t{rss_kb} kB\n",
                encoding="utf-8",
            )
            (pdir / "cmdline").write_bytes(b"\x00".join(s.encode("utf-8") for s in cmdline) + b"\x00")
            # Put a canary secret in mock environ to verify it is NEVER read/logged
            (pdir / "environ").write_bytes(b"SECRET_API_KEY=ENV_CANARY_DO_NOT_LEAK\x00")


class TestHostHealthMonitor(unittest.TestCase):
    def test_normal_sampling_no_snapshot_below_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_dir = root / "proc"
            log_dir = root / "logs"

            # 30% memory used (70% MemAvailable)
            create_mock_proc(
                proc_dir,
                mem_total_kb=10000000,
                mem_avail_kb=7000000,
                cpu_line="cpu  1000 0 500 8000 500 0 0 0 0 0",
            )
            m = mon.HostHealthMonitor(
                log_dir=log_dir,
                proc_root=proc_dir,
                mem_threshold_pct=85.0,
                snapshot_cooldown_sec=60.0,
            )
            rec1, snap1 = m.collect_once(now_mono=100.0)
            self.assertEqual(rec1["mem_used_pct"], 30.0)
            self.assertFalse(rec1["mem_high"])
            self.assertFalse(rec1["snapshot_triggered"])
            self.assertIsNone(rec1["cpu_pct"])
            self.assertIsNone(snap1)
            self.assertEqual(rec1["load1"], 1.23)
            self.assertEqual(rec1["psi_mem"]["some_avg10"], 1.25)
            self.assertEqual(rec1["psi_mem"]["full_total_us"], 23456)
            self.assertGreater(rec1["root_disk"]["total_gib"], 0)
            self.assertFalse((log_dir / "snapshots.jsonl").exists())

            # Second tick advances CPU ticks: +200 user, +50 sys, +700 idle, +50 iowait -> dt=1000, busy=25%, iowait=5%
            create_mock_proc(
                proc_dir,
                mem_total_kb=10000000,
                mem_avail_kb=7000000,
                cpu_line="cpu  1200 0 550 8700 550 0 0 0 0 0",
            )
            rec2, snap2 = m.collect_once(now_mono=110.0)
            self.assertEqual(rec2["cpu_pct"], 25.0)
            self.assertEqual(rec2["cpu_iowait_pct"], 5.0)
            self.assertIsNone(snap2)

    def test_high_memory_snapshot_cooldown_and_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_dir = root / "proc"
            log_dir = root / "logs"

            secret_token = "SUPER_SECRET_TOKEN_XYZ987"
            secret_url = "https://admin:SecretPass99@internal.local/.vscode-server/extensions/fake.ext"
            sample_procs = [
                (
                    8330,
                    8087,
                    "MainThread",
                    600000,
                    [
                        "/home/ubuntu/.vscode-server/cli/servers/Stable-abc/server/node",
                        "/home/ubuntu/.vscode-server/cli/servers/Stable-abc/server/out/bootstrap-fork",
                        "--type=extensionHost",
                        f"--auth-token={secret_token}",
                    ],
                ),
                (
                    9686,
                    8330,
                    "MainThread",
                    450000,
                    [
                        "/home/ubuntu/.vscode-server/cli/servers/Stable-abc/server/node",
                        "/home/ubuntu/.vscode-server/extensions/ms-python.python-2026.10.0-linux-x64/dist/server.js",
                        "--api-key",
                        secret_token,
                    ],
                ),
                (
                    9835,
                    8330,
                    "codex",
                    300000,
                    [
                        "/home/ubuntu/.vscode-server/extensions/openai.chatgpt-26.1201.41126-linux-x64/bin/codex",
                        "--secret",
                        secret_token,
                    ],
                ),
                (
                    9999,
                    1,
                    "python3",
                    200000,
                    [
                        "/usr/bin/python3",
                        "-c",
                        f"x = '/home/ubuntu/.vscode-server/extensions/fake.inline'; tok = '{secret_token}'",
                        secret_url,
                    ],
                ),
            ]

            # 90% memory used (MemAvailable = 10%)
            create_mock_proc(
                proc_dir,
                mem_total_kb=10000000,
                mem_avail_kb=1000000,
                procs=sample_procs,
            )

            m = mon.HostHealthMonitor(
                log_dir=log_dir,
                proc_root=proc_dir,
                mem_threshold_pct=85.0,
                snapshot_cooldown_sec=60.0,
                top_n=10,
            )

            # t=100: first breach -> snapshot MUST trigger
            rec1, snap1 = m.collect_once(now_mono=100.0)
            self.assertTrue(rec1["mem_high"])
            self.assertTrue(rec1["snapshot_triggered"])
            self.assertIsNotNone(snap1)

            # t=110, 120, 159: sustained breach inside 60s cooldown -> MUST NOT trigger
            for t in (110.0, 120.0, 159.9):
                rec, snap = m.collect_once(now_mono=t)
                self.assertTrue(rec["mem_high"])
                self.assertFalse(rec["snapshot_triggered"])
                self.assertIsNone(snap)

            # t=160: cooldown elapsed -> snapshot MUST trigger again
            rec_after, snap_after = m.collect_once(now_mono=160.0)
            self.assertTrue(rec_after["mem_high"])
            self.assertTrue(rec_after["snapshot_triggered"])
            self.assertIsNotNone(snap_after)

            # Verify snapshots.jsonl has exactly 2 snapshots
            snap_lines = (log_dir / "snapshots.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(snap_lines), 2)

            # Verify privacy: no secrets, no URLs, no env canary, no raw cmdline field
            all_log_text = (
                (log_dir / "metrics.jsonl").read_text(encoding="utf-8")
                + (log_dir / "snapshots.jsonl").read_text(encoding="utf-8")
            )
            self.assertNotIn(secret_token, all_log_text)
            self.assertNotIn("SecretPass99", all_log_text)
            self.assertNotIn("ENV_CANARY_DO_NOT_LEAK", all_log_text)
            self.assertNotIn("fake.inline", all_log_text)
            self.assertNotIn("fake.ext", all_log_text)
            self.assertNotIn("cmdline", all_log_text)

            # Verify safe role classification & ordering by RSS descending
            first_snap = json.loads(snap_lines[0])
            roles = {p["pid"]: p["role"] for p in first_snap["top_procs"]}
            self.assertEqual([p["pid"] for p in first_snap["top_procs"]], [8330, 9686, 9835, 9999])
            self.assertEqual(roles[8330], "vscode-server:extensionHost")
            self.assertEqual(roles[9686], "vscode-ext:ms-python.python")
            self.assertEqual(roles[9835], "vscode-ext:openai.chatgpt")
            self.assertEqual(roles[9999], "python")

            # Verify allowed fields per process entry
            for p in first_snap["top_procs"]:
                self.assertEqual(set(p.keys()), {"pid", "ppid", "comm", "rss_kb", "rss_mib", "role"})

    def test_log_permissions_and_hard_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc_dir = root / "proc"
            log_dir = root / "logs"
            create_mock_proc(proc_dir, mem_total_kb=10000000, mem_avail_kb=6000000)

            max_bytes = 1200
            backups = 2
            hard_cap = max_bytes * (backups + 1)

            m = mon.HostHealthMonitor(
                log_dir=log_dir,
                proc_root=proc_dir,
                metrics_max_bytes=max_bytes,
                metrics_backups=backups,
            )
            for i in range(40):
                m.collect_once(now_mono=float(i * 10))

            files = sorted(log_dir.glob("metrics.jsonl*"))
            self.assertEqual(len(files), backups + 1)
            total_bytes = sum(f.stat().st_size for f in files)
            self.assertLessEqual(total_bytes, hard_cap)
            for f in files:
                self.assertLessEqual(f.stat().st_size, max_bytes)
                mode = stat.S_IMODE(f.stat().st_mode)
                self.assertEqual(mode, 0o640)

            dir_mode = stat.S_IMODE(log_dir.stat().st_mode)
            self.assertEqual(dir_mode, 0o750)

    def test_source_never_reads_environ(self) -> None:
        import ast

        src = (Path(__file__).resolve().parent / "host_health_monitor.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Ignore module/function docstrings; check all executable string literals.
                self.assertNotIn("/environ", node.value)
                self.assertNotEqual(node.value.strip(), "environ")
            if isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "environ")

    def test_live_proc_isolated_low_threshold_oneshot(self) -> None:
        """One-shot CLI run against real /proc with --mem-threshold 1 in temp dir (no RAM allocation)."""
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td) / "live-test-logs"
            script = Path(__file__).resolve().parent / "host_health_monitor.py"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--log-dir",
                    str(log_dir),
                    "--interval",
                    "0.5",
                    "--mem-threshold",
                    "1",
                    "--snapshot-cooldown",
                    "60",
                    "--top-n",
                    "15",
                    "--max-samples",
                    "3",
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0)
            metrics = [
                json.loads(line)
                for line in (log_dir / "metrics.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            snaps = [
                json.loads(line)
                for line in (log_dir / "snapshots.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            # 3 samples within ~1s: all 3 mem_high=True, but cooldown=60s allows ONLY 1 snapshot!
            self.assertEqual(len(metrics), 3)
            self.assertEqual(len(snaps), 1)
            self.assertTrue(metrics[0]["snapshot_triggered"])
            self.assertFalse(metrics[1]["snapshot_triggered"])
            self.assertFalse(metrics[2]["snapshot_triggered"])
            self.assertIsNotNone(metrics[1]["cpu_pct"])
            self.assertGreater(len(snaps[0]["top_procs"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
