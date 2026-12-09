#!/usr/bin/env python3
"""Independent, low-overhead Linux host health monitor.

Reads only from /proc and os.statvfs('/') using Python's standard library.
- Samples memory (MemAvailable-based), swap, CPU/load, memory PSI, and root disk.
- Triggers rate-limited top-RSS process snapshots when memory usage >= threshold.
- Records only safe, normalized process role summaries (never full cmdline or env).
- Writes permission-restricted, strictly size-capped local JSONL logs.
- Opens no network ports and sends no external notifications.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TZ_BEIJING = datetime.timezone(datetime.timedelta(hours=8))

ALLOWED_VSCODE_TYPES = frozenset(
    {
        "extensionHost",
        "fileWatcher",
        "ptyHost",
        "agentHost",
        "renderer",
        "utility",
        "gpu-process",
        "zygote",
        "watcherService",
        "searchService",
        "languageService",
        "shared-process",
    }
)

ALLOWED_BROWSER_TYPES = frozenset(
    {
        "renderer",
        "gpu-process",
        "utility",
        "zygote",
        "broker",
        "crashpad-handler",
        "ppapi",
    }
)

KNOWN_VSCODE_BIN_ROLES = {
    "server-main.js": "vscode-server:main",
    "code-server": "vscode-server:cli",
    "copilot-runtime": "vscode-server:copilot-runtime",
    "jsonServerMain": "vscode-server:json-lang",
    "jsonServerMain.js": "vscode-server:json-lang",
    "cssServerMain": "vscode-server:css-lang",
    "cssServerMain.js": "vscode-server:css-lang",
    "htmlServerMain": "vscode-server:html-lang",
    "htmlServerMain.js": "vscode-server:html-lang",
    "tsserver.js": "vscode-server:tsserver",
    "eslintServer.js": "vscode-server:eslint",
    "shellIntegration-bash.sh": "vscode-server:shell-integration",
    "shellIntegration.zsh": "vscode-server:shell-integration",
}

KNOWN_PYTHON_TOOLS = frozenset(
    {"uvicorn", "gunicorn", "celery", "pytest", "flask", "django-admin", "pip", "pip3"}
)

RE_EXT_PATH = re.compile(
    r"/(?P<flavor>\.vscode-server|\.cursor-server|\.windsurf-server)"
    r"/extensions/(?P<ext>[A-Za-z0-9][A-Za-z0-9._-]{1,120})(?:/|$)"
)
RE_BUILTIN_EXT_PATH = re.compile(
    r"/(?P<flavor>\.vscode-server|\.cursor-server|\.windsurf-server)"
    r"/bin/[^/\s]+/extensions/(?P<ext>[A-Za-z0-9][A-Za-z0-9._-]{1,64})(?:/|$)"
)
RE_SERVER_BIN_PATH = re.compile(
    r"/(?P<flavor>\.vscode-server|\.cursor-server|\.windsurf-server)"
    r"/(?:bin|cli)/[^\s]+"
)
RE_EXT_STRIP_VERSION = re.compile(
    r"^([A-Za-z0-9_-]+\.[A-Za-z0-9._-]+?)-\d+\.\d+.*$"
)
RE_SAFE_TOKEN = re.compile(r"[^A-Za-z0-9._:-]+")
RE_SAFE_PATH_CHARS = re.compile(r"^[\x21-\x7e]+$")

# Flags whose next argument is inline code/expression and must never be inspected as a path.
INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "-p", "--print"})


def _sanitize_token(value: str, max_len: int = 64) -> str:
    cleaned = RE_SAFE_TOKEN.sub("_", value.strip())
    return cleaned[:max_len] or "unknown"


def _flavor_prefix(flavor: str) -> str:
    if flavor == ".cursor-server":
        return "cursor"
    if flavor == ".windsurf-server":
        return "windsurf"
    return "vscode"


def _normalize_ext_id(raw_ext: str) -> str:
    m = RE_EXT_STRIP_VERSION.match(raw_ext)
    ext_id = m.group(1) if m else raw_ext
    return _sanitize_token(ext_id, max_len=64)


def classify_process_role(comm: str, cmdline_parts: List[str]) -> str:
    """Return a strictly allowlisted, sanitized role summary for a process.

    NEVER returns raw command-line arguments, tokens, URLs, workspace paths,
    inline scripts, or environment variables.
    """
    safe_comm = _sanitize_token(comm, max_len=32)

    # Filter out inline-code arguments (e.g. `python3 -c "..."`, `node -e "..."`).
    path_candidates: List[str] = []
    vscode_type: Optional[str] = None
    browser_type: Optional[str] = None
    has_vscode_context = safe_comm == "MainThread"
    is_python_mp = False
    python_tool: Optional[str] = None

    skip_next = False
    for idx, part in enumerate(cmdline_parts):
        if skip_next:
            skip_next = False
            continue
        if not part:
            continue
        if part in INLINE_CODE_FLAGS:
            skip_next = True
            continue

        if part.startswith("--type="):
            val = part[7:]
            if val in ALLOWED_VSCODE_TYPES and vscode_type is None:
                vscode_type = val
            if val in ALLOWED_BROWSER_TYPES and browser_type is None:
                browser_type = val
            continue

        if part == "--multiprocessing-fork":
            is_python_mp = True
            continue

        # Only consider clean single-token absolute filesystem paths (no URLs, no whitespace).
        if len(part) <= 512 and part.startswith("/") and RE_SAFE_PATH_CHARS.match(part):
            path_candidates.append(part)
            if idx == 1 and safe_comm.startswith("python"):
                base = os.path.basename(part)
                if base in KNOWN_PYTHON_TOOLS:
                    python_tool = base

    # 1. Specific VS Code / Cursor / Windsurf third-party extension
    for p in path_candidates:
        m = RE_EXT_PATH.search(p)
        if m:
            prefix = _flavor_prefix(m.group("flavor"))
            ext_id = _normalize_ext_id(m.group("ext"))
            return f"{prefix}-ext:{ext_id}"

    # 2. Built-in VS Code / Cursor / Windsurf extension
    for p in path_candidates:
        m = RE_BUILTIN_EXT_PATH.search(p)
        if m:
            prefix = _flavor_prefix(m.group("flavor"))
            ext_name = _sanitize_token(m.group("ext"), max_len=48)
            return f"{prefix}-builtin:{ext_name}"

    # 3. VS Code / Cursor / Windsurf server runtime components
    detected_flavor = "vscode"
    known_bin_role: Optional[str] = None
    for p in path_candidates:
        m = RE_SERVER_BIN_PATH.search(p)
        if m:
            has_vscode_context = True
            detected_flavor = _flavor_prefix(m.group("flavor"))
            base = os.path.basename(p)
            if base in KNOWN_VSCODE_BIN_ROLES:
                known_bin_role = KNOWN_VSCODE_BIN_ROLES[base].replace(
                    "vscode-", f"{detected_flavor}-", 1
                )

    if has_vscode_context:
        if vscode_type:
            return f"{detected_flavor}-server:{vscode_type}"
        if known_bin_role:
            return known_bin_role
        if safe_comm == "MainThread":
            return f"{detected_flavor}-server:mainthread"
        return f"{detected_flavor}-server:{safe_comm}"

    # 4. Browser helper processes
    if safe_comm in ("chrome", "chromium", "chrome_crashpad", "msedge", "firefox"):
        if browser_type:
            return f"browser:{browser_type}"
        return "browser:main"

    # 5. Python multiprocessing / known WSGI/task tools
    if safe_comm.startswith("python"):
        if is_python_mp:
            return "python:multiprocessing"
        if python_tool:
            return f"python:{python_tool}"
        return "python"

    return f"proc:{safe_comm}"


def read_meminfo(proc_root: Path) -> Dict[str, Any]:
    raw: Dict[str, int] = {}
    with (proc_root / "meminfo").open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                key = parts[0][:-1]
                try:
                    raw[key] = int(parts[1])  # kB
                except ValueError:
                    continue

    mem_total_kb = raw.get("MemTotal", 0)
    if "MemAvailable" in raw:
        mem_avail_kb = raw["MemAvailable"]
    else:
        mem_avail_kb = raw.get("MemFree", 0) + raw.get("Buffers", 0) + raw.get("Cached", 0)

    mem_avail_kb = max(0, min(mem_avail_kb, mem_total_kb))
    mem_used_kb = max(0, mem_total_kb - mem_avail_kb)
    mem_used_pct = round((mem_used_kb / mem_total_kb) * 100.0, 2) if mem_total_kb > 0 else 0.0

    swap_total_kb = raw.get("SwapTotal", 0)
    swap_free_kb = max(0, min(raw.get("SwapFree", 0), swap_total_kb))
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)
    swap_used_pct = round((swap_used_kb / swap_total_kb) * 100.0, 2) if swap_total_kb > 0 else 0.0

    return {
        "mem_total_mib": round(mem_total_kb / 1024.0, 1),
        "mem_avail_mib": round(mem_avail_kb / 1024.0, 1),
        "mem_used_mib": round(mem_used_kb / 1024.0, 1),
        "mem_used_pct": mem_used_pct,
        "swap_total_mib": round(swap_total_kb / 1024.0, 1),
        "swap_free_mib": round(swap_free_kb / 1024.0, 1),
        "swap_used_mib": round(swap_used_kb / 1024.0, 1),
        "swap_used_pct": swap_used_pct,
    }


def read_cpu_ticks(proc_root: Path) -> Optional[Tuple[int, int, int]]:
    """Return (total_ticks, idle_ticks, iowait_ticks) from /proc/stat."""
    try:
        with (proc_root / "stat").open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("cpu "):
                    vals = [int(x) for x in line.split()[1:]]
                    if len(vals) >= 5:
                        idle = vals[3] + vals[4]
                        iowait = vals[4]
                        total = sum(vals)
                        return total, idle, iowait
    except (OSError, ValueError):
        return None
    return None


def compute_cpu_pct(
    prev: Optional[Tuple[int, int, int]], curr: Optional[Tuple[int, int, int]]
) -> Tuple[Optional[float], Optional[float]]:
    if prev is None or curr is None:
        return None, None
    dt = curr[0] - prev[0]
    if dt <= 0:
        return None, None
    didle = curr[1] - prev[1]
    diowait = curr[2] - prev[2]
    used_pct = round(max(0.0, min(100.0, (dt - didle) / dt * 100.0)), 2)
    iowait_pct = round(max(0.0, min(100.0, diowait / dt * 100.0)), 2)
    return used_pct, iowait_pct


def read_loadavg(proc_root: Path) -> Dict[str, Any]:
    with (proc_root / "loadavg").open("r", encoding="utf-8", errors="replace") as f:
        parts = f.read().split()
    return {
        "load1": float(parts[0]),
        "load5": float(parts[1]),
        "load15": float(parts[2]),
    }


def read_memory_psi(proc_root: Path) -> Optional[Dict[str, Any]]:
    psi_path = proc_root / "pressure" / "memory"
    if not psi_path.exists():
        return None
    result: Dict[str, Any] = {}
    try:
        with psi_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.strip().split()
                if not parts or parts[0] not in ("some", "full"):
                    continue
                kind = parts[0]
                for token in parts[1:]:
                    if "=" not in token:
                        continue
                    k, v = token.split("=", 1)
                    if k in ("avg10", "avg60", "avg300"):
                        result[f"{kind}_{k}"] = float(v)
                    elif k == "total":
                        result[f"{kind}_total_us"] = int(v)
    except (OSError, ValueError):
        return None
    return result or None


def read_root_disk(path: str = "/") -> Dict[str, Any]:
    st = os.statvfs(path)
    frsize = st.f_frsize or st.f_bsize
    total_bytes = st.f_blocks * frsize
    free_bytes = st.f_bfree * frsize
    avail_bytes = st.f_bavail * frsize
    used_bytes = max(0, total_bytes - free_bytes)
    # Match df's used% formula: used / (used + avail)
    non_root_total = used_bytes + avail_bytes
    used_pct = round((used_bytes / non_root_total) * 100.0, 2) if non_root_total > 0 else 0.0
    gib = 1024.0 ** 3
    return {
        "total_gib": round(total_bytes / gib, 2),
        "used_gib": round(used_bytes / gib, 2),
        "avail_gib": round(avail_bytes / gib, 2),
        "used_pct": used_pct,
    }


def read_top_processes(proc_root: Path, top_n: int = 20) -> List[Dict[str, Any]]:
    procs: List[Dict[str, Any]] = []
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return procs

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        pdir = Path(entry.path)

        comm = ""
        ppid = 0
        rss_kb = 0
        try:
            with (pdir / "status").open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("Name:"):
                        comm = line.split(":", 1)[1].strip()
                    elif line.startswith("PPid:"):
                        ppid = int(line.split(":", 1)[1].strip())
                    elif line.startswith("VmRSS:"):
                        val = line.split(":", 1)[1].strip().split()[0]
                        rss_kb = int(val)
        except (OSError, ValueError, IndexError):
            continue

        if rss_kb <= 0:
            continue

        procs.append(
            {
                "pid": pid,
                "ppid": ppid,
                "comm": comm[:64],
                "rss_kb": rss_kb,
                "rss_mib": round(rss_kb / 1024.0, 1),
            }
        )

    procs.sort(key=lambda item: item["rss_kb"], reverse=True)
    top = procs[:top_n]

    # Only read /proc/<pid>/cmdline for the selected top-N processes to minimize overhead,
    # and strictly classify into a safe role summary without storing raw cmdline.
    # /proc/<pid>/environ is NEVER opened.
    for item in top:
        pid = item["pid"]
        parts: List[str] = []
        try:
            with (proc_root / str(pid) / "cmdline").open("rb") as f:
                raw = f.read(8192)
            if raw:
                parts = [p.decode("utf-8", "replace") for p in raw.split(b"\x00") if p]
        except OSError:
            parts = []
        item["role"] = classify_process_role(item["comm"], parts)

    return top


class SizeCappedJsonlWriter:
    """Append-only local JSONL writer with strict permission and total-size cap.

    Total size on disk for this stream is bounded by:
        max_bytes * (backup_count + 1)
    assuming each individual JSON line is smaller than max_bytes.
    """

    def __init__(
        self,
        log_path: Path,
        max_bytes: int,
        backup_count: int,
        file_mode: int = 0o640,
        dir_mode: int = 0o750,
    ) -> None:
        if max_bytes < 512:
            raise ValueError("max_bytes must be >= 512")
        if backup_count < 0:
            raise ValueError("backup_count must be >= 0")
        self.log_path = log_path
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.file_mode = file_mode
        self.dir_mode = dir_mode
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        parent = self.log_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, self.dir_mode)
        except PermissionError:
            pass

    def _rotate(self) -> None:
        if self.backup_count == 0:
            if self.log_path.exists():
                self.log_path.unlink()
            return

        oldest = Path(f"{self.log_path}.{self.backup_count}")
        if oldest.exists():
            oldest.unlink()

        for idx in range(self.backup_count - 1, 0, -1):
            src = Path(f"{self.log_path}.{idx}")
            dst = Path(f"{self.log_path}.{idx + 1}")
            if src.exists():
                os.replace(src, dst)

        if self.log_path.exists():
            os.replace(self.log_path, Path(f"{self.log_path}.1"))

    def write_record(self, record: Dict[str, Any]) -> None:
        payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        try:
            curr_size = self.log_path.stat().st_size
        except FileNotFoundError:
            curr_size = 0

        if curr_size > 0 and curr_size + len(payload) > self.max_bytes:
            self._rotate()

        fd = os.open(
            str(self.log_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            self.file_mode,
        )
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        try:
            os.chmod(self.log_path, self.file_mode)
        except PermissionError:
            pass


def format_timestamps(now_utc: Optional[datetime.datetime] = None) -> Tuple[str, str]:
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    ts_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_bj = now_utc.astimezone(TZ_BEIJING).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    return ts_bj, ts_utc


class HostHealthMonitor:
    def __init__(
        self,
        log_dir: Path,
        proc_root: Path = Path("/proc"),
        disk_path: str = "/",
        interval_sec: float = 10.0,
        mem_threshold_pct: float = 85.0,
        snapshot_cooldown_sec: float = 60.0,
        top_n: int = 20,
        metrics_max_bytes: int = 5 * 1024 * 1024,
        metrics_backups: int = 7,
        snapshots_max_bytes: int = 2 * 1024 * 1024,
        snapshots_backups: int = 4,
    ) -> None:
        self.proc_root = proc_root
        self.disk_path = disk_path
        self.interval_sec = interval_sec
        self.mem_threshold_pct = mem_threshold_pct
        self.snapshot_cooldown_sec = snapshot_cooldown_sec
        self.top_n = top_n

        self.metrics_writer = SizeCappedJsonlWriter(
            log_dir / "metrics.jsonl",
            max_bytes=metrics_max_bytes,
            backup_count=metrics_backups,
        )
        self.snapshots_writer = SizeCappedJsonlWriter(
            log_dir / "snapshots.jsonl",
            max_bytes=snapshots_max_bytes,
            backup_count=snapshots_backups,
        )

        self._prev_cpu: Optional[Tuple[int, int, int]] = None
        self._last_snapshot_mono: Optional[float] = None

    def collect_once(self, now_mono: Optional[float] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        if now_mono is None:
            now_mono = time.monotonic()
        ts_bj, ts_utc = format_timestamps()

        mem = read_meminfo(self.proc_root)
        curr_cpu = read_cpu_ticks(self.proc_root)
        cpu_pct, cpu_iowait_pct = compute_cpu_pct(self._prev_cpu, curr_cpu)
        self._prev_cpu = curr_cpu

        load = read_loadavg(self.proc_root)
        psi_mem = read_memory_psi(self.proc_root)
        root_disk = read_root_disk(self.disk_path)

        mem_high = mem["mem_used_pct"] >= self.mem_threshold_pct
        snapshot_record: Optional[Dict[str, Any]] = None
        snapshot_triggered = False

        if mem_high:
            cooldown_elapsed = (
                self._last_snapshot_mono is None
                or (now_mono - self._last_snapshot_mono) >= self.snapshot_cooldown_sec
            )
            if cooldown_elapsed:
                top_procs = read_top_processes(self.proc_root, top_n=self.top_n)
                snapshot_record = {
                    "ts": ts_bj,
                    "ts_utc": ts_utc,
                    "trigger": f"mem_used_pct>={self.mem_threshold_pct:g}",
                    "mem_used_pct": mem["mem_used_pct"],
                    "mem_avail_mib": mem["mem_avail_mib"],
                    "mem_total_mib": mem["mem_total_mib"],
                    "swap_used_mib": mem["swap_used_mib"],
                    "swap_used_pct": mem["swap_used_pct"],
                    "psi_mem": psi_mem,
                    "top_procs": top_procs,
                }
                self.snapshots_writer.write_record(snapshot_record)
                self._last_snapshot_mono = now_mono
                snapshot_triggered = True

        metrics_record: Dict[str, Any] = {
            "ts": ts_bj,
            "ts_utc": ts_utc,
            "mem_total_mib": mem["mem_total_mib"],
            "mem_avail_mib": mem["mem_avail_mib"],
            "mem_used_mib": mem["mem_used_mib"],
            "mem_used_pct": mem["mem_used_pct"],
            "swap_total_mib": mem["swap_total_mib"],
            "swap_free_mib": mem["swap_free_mib"],
            "swap_used_mib": mem["swap_used_mib"],
            "swap_used_pct": mem["swap_used_pct"],
            "cpu_pct": cpu_pct,
            "cpu_iowait_pct": cpu_iowait_pct,
            "load1": load["load1"],
            "load5": load["load5"],
            "load15": load["load15"],
            "psi_mem": psi_mem,
            "root_disk": root_disk,
            "mem_high": mem_high,
            "snapshot_triggered": snapshot_triggered,
        }
        self.metrics_writer.write_record(metrics_record)
        return metrics_record, snapshot_record

    def run_loop(self, stop_event: threading.Event, max_samples: int = 0) -> None:
        # Warm up CPU baseline so the first logged sample after interval or second sample has CPU%.
        # We intentionally log immediately on startup so operators see a fresh sample right away.
        count = 0
        next_tick = time.monotonic()
        while not stop_event.is_set():
            try:
                self.collect_once(now_mono=time.monotonic())
            except Exception as exc:  # pragma: no cover - defensive runtime guard
                print(
                    f"[host-health-monitor] sample error: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            count += 1
            if max_samples > 0 and count >= max_samples:
                break
            next_tick += self.interval_sec
            sleep_for = next_tick - time.monotonic()
            if sleep_for < 0:
                next_tick = time.monotonic()
                sleep_for = 0.0
            if sleep_for > 0:
                stop_event.wait(timeout=sleep_for)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Independent low-overhead Linux host health monitor (/proc read-only)."
    )
    p.add_argument(
        "--log-dir",
        type=Path,
        default=Path("/var/log/host-health-monitor"),
        help="Directory for local JSONL logs (default: /var/log/host-health-monitor)",
    )
    p.add_argument(
        "--proc-root",
        type=Path,
        default=Path("/proc"),
        help="Procfs root path (default: /proc; override only for isolated testing)",
    )
    p.add_argument(
        "--disk-path",
        type=str,
        default="/",
        help="Mount path for root disk capacity sampling (default: /)",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="Sampling interval in seconds (default: 10)",
    )
    p.add_argument(
        "--mem-threshold",
        type=float,
        default=85.0,
        help="MemAvailable-based memory usage %% threshold for snapshots (default: 85)",
    )
    p.add_argument(
        "--snapshot-cooldown",
        type=float,
        default=60.0,
        help="Minimum seconds between consecutive process snapshots (default: 60)",
    )
    p.add_argument(
        "--top-n",
        type=int,
        default=20,
        help="Number of top-RSS processes to record in each snapshot (default: 20)",
    )
    p.add_argument(
        "--metrics-max-bytes",
        type=int,
        default=5 * 1024 * 1024,
        help="Max bytes per metrics.jsonl file before rotation (default: 5 MiB)",
    )
    p.add_argument(
        "--metrics-backups",
        type=int,
        default=7,
        help="Number of rotated metrics.jsonl backups to retain (default: 7; total <= 40 MiB)",
    )
    p.add_argument(
        "--snapshots-max-bytes",
        type=int,
        default=2 * 1024 * 1024,
        help="Max bytes per snapshots.jsonl file before rotation (default: 2 MiB)",
    )
    p.add_argument(
        "--snapshots-backups",
        type=int,
        default=4,
        help="Number of rotated snapshots.jsonl backups to retain (default: 4; total <= 10 MiB)",
    )
    p.add_argument(
        "--max-samples",
        type=int,
        default=0,
        help="Stop after N samples (0 = run forever; useful for one-shot verification)",
    )
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.interval <= 0:
        print("Error: --interval must be > 0", file=sys.stderr)
        return 2
    if not (0.0 <= args.mem_threshold <= 100.0):
        print("Error: --mem-threshold must be between 0 and 100", file=sys.stderr)
        return 2

    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    monitor = HostHealthMonitor(
        log_dir=args.log_dir,
        proc_root=args.proc_root,
        disk_path=args.disk_path,
        interval_sec=args.interval,
        mem_threshold_pct=args.mem_threshold,
        snapshot_cooldown_sec=args.snapshot_cooldown,
        top_n=args.top_n,
        metrics_max_bytes=args.metrics_max_bytes,
        metrics_backups=args.metrics_backups,
        snapshots_max_bytes=args.snapshots_max_bytes,
        snapshots_backups=args.snapshots_backups,
    )
    monitor.run_loop(stop_event=stop_event, max_samples=args.max_samples)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
