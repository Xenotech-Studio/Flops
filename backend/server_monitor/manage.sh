#!/usr/bin/env bash
# Unified manual lifecycle manager for host-health-monitor (Linux/systemd).
# Commands:
#   bash backend/server_monitor/manage.sh install [--dry-run] [git-ref]
#   bash backend/server_monitor/manage.sh update [--dry-run] [--force] [git-ref]
#   bash backend/server_monitor/manage.sh uninstall [--dry-run]

set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  bash backend/server_monitor/manage.sh install [--dry-run] [git-ref]
  bash backend/server_monitor/manage.sh update [--dry-run] [--force] [git-ref]
  bash backend/server_monitor/manage.sh uninstall [--dry-run]

Commands:
  install     Extract script, unit, and tests from [git-ref] (default: HEAD),
              run unit tests as a normal user, validate accounts/config, refuse
              if any existing/partial install or drop-in exists, install
              atomically, enable/start service, and verify. Rolls back newly
              created files on failure while preserving logs.
  update      Extract script and tests from [git-ref] (default: HEAD), run unit
              tests as a normal user, atomically replace the monitor script
              (root:root 0755), restart only host-health-monitor.service, and
              verify active/running state, stable new PID, and fresh sample.
              Does not modify unit files, ProtectHome, config, or logs.
              Skips restart if bytes match and service is healthy unless --force
              is given; fails if bytes match and service is unhealthy.
  uninstall   Stop and disable host-health-monitor.service, remove only exact
              managed files (non-recursive), preserve logs and non-managed
              files, refuse third-party units or drop-in overrides, and verify
              final state.

Options:
  --dry-run   Validate and report planned actions without sudo or writes.
  --force     (update only) Reinstall, restart, and verify even if bytes match.
  -h, --help  Show this help message.
EOF
}

log() { printf '[server-monitor-manage] %s\n' "$*"; }
err() { printf '[server-monitor-manage] ERROR: %s\n' "$*" >&2; }
die() { err "$*"; exit 1; }

if [[ $# -eq 0 ]]; then
  usage >&2
  exit 2
fi

SUBCMD="$1"
shift
case "$SUBCMD" in
  -h|--help) usage; exit 0 ;;
  install|update|uninstall) ;;
  *) err "unknown command: $SUBCMD"; usage >&2; exit 2 ;;
esac

DRY_RUN=0
FORCE=0
GIT_REF=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --force)
      if [[ "$SUBCMD" != "update" ]]; then
        err "--force is only supported for 'update'"
        usage >&2
        exit 2
      fi
      FORCE=1
      shift
      ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -*) err "unknown option: $1"; usage >&2; exit 2 ;;
    *)
      if [[ "$SUBCMD" == "uninstall" ]]; then
        err "uninstall does not accept positional arguments: $1"
        usage >&2
        exit 2
      fi
      if [[ -n "$GIT_REF" ]]; then
        err "unexpected extra argument: $1"
        usage >&2
        exit 2
      fi
      GIT_REF="$1"
      shift
      ;;
  esac
done

if [[ $# -gt 0 ]]; then
  if [[ "$SUBCMD" == "uninstall" || -n "$GIT_REF" || $# -gt 1 ]]; then
    err "unexpected extra arguments: $*"
    usage >&2
    exit 2
  fi
  GIT_REF="$1"
fi

if [[ "$SUBCMD" != "uninstall" ]]; then
  GIT_REF="${GIT_REF:-HEAD}"
  [[ "$GIT_REF" != -* ]] || { err "invalid git ref: $GIT_REF"; exit 2; }
fi

if [[ "${EUID}" -eq 0 ]]; then
  err "do not run as root; run as a normal user (sudo is used only for privileged steps)"
  exit 2
fi

# Fixed production constants (no environment-variable overrides).
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)"
readonly PYTHON_BIN="/usr/bin/python3"
readonly LOCK_DIR="/opt"
readonly TARGET_DIR="/opt/host-health-monitor"
readonly TARGET_SCRIPT="${TARGET_DIR}/host_health_monitor.py"
readonly UNIT_DIR="/etc/systemd/system"
readonly UNIT_NAME="host-health-monitor.service"
readonly UNIT_PATH="${UNIT_DIR}/${UNIT_NAME}"
readonly DROPIN_DIR="${UNIT_PATH}.d"
readonly LOG_DIR="/var/log/host-health-monitor"
readonly METRICS_FILE="${LOG_DIR}/metrics.jsonl"
readonly VERIFY_TIMEOUT="15"
readonly POLL_INTERVAL="0.5"
readonly STABLE_WAIT="2"

readonly REL_MONITOR="backend/server_monitor/host_health_monitor.py"
readonly REL_TEST="backend/server_monitor/test_host_health_monitor.py"
readonly REL_UNIT="backend/server_monitor/host-health-monitor.service"

[[ -x "$PYTHON_BIN" ]] || die "python not executable: $PYTHON_BIN"
for cmd in git cmp flock systemctl getent; do
  command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
done

umask 077
TMP_DIR="$(mktemp -d /tmp/server-monitor-manage.XXXXXX)"
cleanup() {
  rm -rf -- "$TMP_DIR"
}
trap cleanup EXIT

# Single cross-user lock on a stable directory FD that exists before install and after uninstall.
if [[ "$DRY_RUN" -eq 0 ]]; then
  [[ -d "$LOCK_DIR" ]] || die "lock directory missing: ${LOCK_DIR}"
  exec 9<"$LOCK_DIR"
  if ! flock -n 9; then
    die "another server_monitor manage operation is already running (lock: ${LOCK_DIR})"
  fi
fi

# Shared state populated by helpers.
COMMIT=""
SHORT_COMMIT=""
STAGED_SCRIPT="${TMP_DIR}/host_health_monitor.py"
STAGED_TEST="${TMP_DIR}/test_host_health_monitor.py"
STAGED_UNIT="${TMP_DIR}/host-health-monitor.service"
BACKUP_SCRIPT="${TMP_DIR}/host_health_monitor.py.prev"

SVC_LOAD=""
SVC_ACTIVE=""
SVC_SUB=""
SVC_PID="0"
SVC_START_MONO="0"
SVC_NRESTARTS="0"
SVC_FRAGMENT=""
SVC_DROPINS=""
SVC_UNIT_FILE_STATE=""

UNIT_USER=""
UNIT_GROUP=""

extract_and_test_commit() {
  local need_unit="$1"
  COMMIT="$(git -C "$REPO_ROOT" rev-parse --verify "${GIT_REF}^{commit}" 2>/dev/null)" \
    || die "invalid git ref: $GIT_REF"
  SHORT_COMMIT="$(git -C "$REPO_ROOT" rev-parse --short "$COMMIT")"

  git -C "$REPO_ROOT" show "${COMMIT}:${REL_MONITOR}" > "$STAGED_SCRIPT" \
    || die "failed to extract ${REL_MONITOR} at ${SHORT_COMMIT}"
  git -C "$REPO_ROOT" show "${COMMIT}:${REL_TEST}" > "$STAGED_TEST" \
    || die "failed to extract ${REL_TEST} at ${SHORT_COMMIT}"
  chmod 0700 "$STAGED_SCRIPT"
  chmod 0600 "$STAGED_TEST"

  if [[ "$need_unit" -eq 1 ]]; then
    git -C "$REPO_ROOT" show "${COMMIT}:${REL_UNIT}" > "$STAGED_UNIT" \
      || die "failed to extract ${REL_UNIT} at ${SHORT_COMMIT}"
    chmod 0600 "$STAGED_UNIT"
  fi

  log "Running unit tests for ${SHORT_COMMIT} with ${PYTHON_BIN} (user=$(id -un))..."
  if ! PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -m unittest discover -s "$TMP_DIR" -p 'test_*.py' -v; then
    die "unit tests failed for ${SHORT_COMMIT}; production untouched"
  fi
}

read_service_state() {
  SVC_LOAD=""
  SVC_ACTIVE=""
  SVC_SUB=""
  SVC_PID="0"
  SVC_START_MONO="0"
  SVC_NRESTARTS="0"
  SVC_FRAGMENT=""
  SVC_DROPINS=""
  SVC_UNIT_FILE_STATE=""
  local out k v
  out="$(systemctl show --no-pager \
    -p LoadState -p ActiveState -p SubState -p MainPID \
    -p ExecMainStartTimestampMonotonic -p NRestarts \
    -p FragmentPath -p DropInPaths -p UnitFileState \
    "$UNIT_NAME")" || return 1
  while IFS='=' read -r k v; do
    case "$k" in
      LoadState) SVC_LOAD="$v" ;;
      ActiveState) SVC_ACTIVE="$v" ;;
      SubState) SVC_SUB="$v" ;;
      MainPID) SVC_PID="${v:-0}" ;;
      ExecMainStartTimestampMonotonic) SVC_START_MONO="${v:-0}" ;;
      NRestarts) SVC_NRESTARTS="${v:-0}" ;;
      FragmentPath) SVC_FRAGMENT="$v" ;;
      DropInPaths) SVC_DROPINS="$v" ;;
      UnitFileState) SVC_UNIT_FILE_STATE="$v" ;;
    esac
  done <<< "$out"
}

is_service_healthy() {
  [[ "$SVC_ACTIVE" == "active" && "$SVC_SUB" == "running" \
    && "$SVC_PID" =~ ^[0-9]+$ && "$SVC_PID" -gt 0 ]]
}

find_wants_symlinks() {
  local p
  shopt -s nullglob
  for p in "${UNIT_DIR}"/*.wants/"${UNIT_NAME}"; do
    printf '%s\n' "$p"
  done
  shopt -u nullglob
}

# Validate systemd unit file content; prints "user|group" on stdout.
validate_unit_file() {
  local unit_file="$1"
  local mode="$2"
  local parsed
  parsed="$("$PYTHON_BIN" - "$unit_file" "$mode" "$PYTHON_BIN" "$TARGET_SCRIPT" "$LOG_DIR" <<'PY'
import sys

unit_path, mode, py_bin, target_script, log_dir = sys.argv[1:6]
section = ""
service: dict[str, list[str]] = {}

with open(unit_path, "r", encoding="utf-8") as f:
    raw_lines = f.read().splitlines()

# Join systemd backslash line continuations.
logical: list[str] = []
buf = ""
for line in raw_lines:
    stripped = line.strip()
    if not buf and (not stripped or stripped.startswith(("#", ";"))):
        continue
    if line.endswith("\\"):
        buf += line[:-1] + " "
    else:
        buf += line
        logical.append(buf)
        buf = ""
if buf:
    logical.append(buf)

for line in logical:
    s = line.strip()
    if s.startswith("[") and s.endswith("]"):
        section = s[1:-1]
        continue
    if section == "Service" and "=" in s:
        k, v = s.split("=", 1)
        service.setdefault(k.strip(), []).append(v.strip())

def last_val(key: str) -> str:
    vals = service.get(key, [])
    return vals[-1] if vals else ""

exec_start = last_val("ExecStart")
expected_prefix = f"{py_bin} {target_script}"
if not (exec_start == expected_prefix or exec_start.startswith(expected_prefix + " ")):
    sys.stderr.write(f"ExecStart does not match managed monitor ({expected_prefix}): {exec_start!r}\n")
    sys.exit(1)

logs_dir = last_val("LogsDirectory")
rw_paths = " ".join(service.get("ReadWritePaths", [])).split()
user = last_val("User")
group = last_val("Group")

if mode == "install":
    if not user or not group:
        sys.stderr.write("unit must specify both User= and Group=\n")
        sys.exit(1)
    if last_val("ProtectHome") != "yes":
        sys.stderr.write("unit must set ProtectHome=yes\n")
        sys.exit(1)
    if logs_dir != "host-health-monitor":
        sys.stderr.write(f"unit LogsDirectory must be host-health-monitor (got: {logs_dir!r})\n")
        sys.exit(1)
    if log_dir not in rw_paths:
        sys.stderr.write(f"unit ReadWritePaths must include {log_dir}\n")
        sys.exit(1)
elif mode == "uninstall":
    if logs_dir != "host-health-monitor" and log_dir not in rw_paths:
        sys.stderr.write("unit does not reference managed host-health-monitor log paths\n")
        sys.exit(1)
else:
    sys.stderr.write(f"invalid validation mode: {mode}\n")
    sys.exit(2)

print(f"{user}|{group}")
PY
  )" || return 1
  IFS='|' read -r UNIT_USER UNIT_GROUP <<< "$parsed"
}

snapshot_metrics() {
  "$PYTHON_BIN" - "$METRICS_FILE" <<'PY'
import hashlib, os, sys, time
path = sys.argv[1]
now = int(time.time())
try:
    st = os.stat(path)
    last = b""
    with open(path, "rb") as f:
        for line in f:
            s = line.strip()
            if s:
                last = s
    h = hashlib.sha256(last).hexdigest() if last else ""
    print(f"1|{st.st_ino}|{st.st_size}|{st.st_mtime_ns}|{now}|{h}")
except FileNotFoundError:
    print(f"0|0|0|0|{now}|")
PY
}

has_new_sample() {
  local pre_snap="$1"
  "$PYTHON_BIN" - "$METRICS_FILE" "$pre_snap" <<'PY'
import datetime, hashlib, json, os, sys
path, pre = sys.argv[1], sys.argv[2]
p_ex, p_ino, p_sz, p_mt, p_now, p_hash = pre.split("|", 5)
p_ino, p_sz, p_mt, p_now = int(p_ino), int(p_sz), int(p_mt), int(p_now)
try:
    st = os.stat(path)
    if st.st_size <= 0:
        sys.exit(1)
    last = b""
    with open(path, "rb") as f:
        for line in f:
            s = line.strip()
            if s:
                last = s
    if not last:
        sys.exit(1)
    h = hashlib.sha256(last).hexdigest()
    grew = (p_ex == "0") or (st.st_ino != p_ino) or (st.st_size > p_sz) or (st.st_mtime_ns > p_mt and h != p_hash)
    if not grew:
        sys.exit(1)
    rec = json.loads(last.decode("utf-8"))
    if not isinstance(rec, dict) or "ts_utc" not in rec or "mem_used_pct" not in rec:
        sys.exit(1)
    dt = datetime.datetime.strptime(rec["ts_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    if int(dt.timestamp()) < p_now:
        sys.exit(1)
    sys.exit(0)
except Exception:
    sys.exit(1)
PY
}

install_atomic() {
  local src="$1"
  local dst="$2"
  local mode="$3"
  local dst_dir base tmp_dst
  dst_dir="$(dirname -- "$dst")"
  base="$(basename -- "$dst")"
  tmp_dst="$(sudo -n mktemp "${dst_dir}/.${base}.tmp.XXXXXX")" || return 1
  if ! sudo -n install -o root -g root -m "$mode" -- "$src" "$tmp_dst"; then
    sudo -n rm -f -- "$tmp_dst" || true
    return 1
  fi
  if ! sudo -n mv -f -- "$tmp_dst" "$dst"; then
    sudo -n rm -f -- "$tmp_dst" || true
    return 1
  fi
}

verify_after_restart() {
  local old_pid="$1"
  local old_start="$2"
  local pre_snap="$3"
  local require_enabled="${4:-0}"
  local deadline first_pid="" first_start="" sample_ok=0

  deadline="$("$PYTHON_BIN" -c 'import sys, time; print(time.monotonic() + float(sys.argv[1]))' "$VERIFY_TIMEOUT")"
  while true; do
    if read_service_state; then
      if [[ "$SVC_ACTIVE" == "failed" ]]; then
        err "service entered failed state (SubState=${SVC_SUB}, MainPID=${SVC_PID})"
        return 1
      fi
      if is_service_healthy; then
        if [[ "$SVC_NRESTARTS" =~ ^[0-9]+$ && "$SVC_NRESTARTS" -gt 0 ]]; then
          err "service restarted unexpectedly (NRestarts=${SVC_NRESTARTS})"
          return 1
        fi
        if [[ "$SVC_PID" != "$old_pid" || "$SVC_START_MONO" != "$old_start" ]]; then
          if [[ -z "$first_pid" ]]; then
            first_pid="$SVC_PID"
            first_start="$SVC_START_MONO"
          elif [[ "$SVC_PID" != "$first_pid" || "$SVC_START_MONO" != "$first_start" ]]; then
            err "service PID changed during verification (${first_pid} -> ${SVC_PID})"
            return 1
          fi
          if has_new_sample "$pre_snap"; then
            sample_ok=1
            break
          fi
        fi
      fi
    fi
    if "$PYTHON_BIN" -c 'import sys, time; sys.exit(0 if time.monotonic() >= float(sys.argv[1]) else 1)' "$deadline"; then
      break
    fi
    sleep "$POLL_INTERVAL"
  done

  if [[ -z "$first_pid" || "$sample_ok" -ne 1 ]]; then
    err "post-restart verification timed out (ActiveState=${SVC_ACTIVE:-?}, SubState=${SVC_SUB:-?}, MainPID=${SVC_PID:-?}, sample_ok=${sample_ok})"
    return 1
  fi

  if [[ "$STABLE_WAIT" != "0" ]]; then
    sleep "$STABLE_WAIT"
  fi
  read_service_state || { err "failed to query ${UNIT_NAME} during stability check"; return 1; }
  if ! is_service_healthy; then
    err "service became unhealthy during stability check (ActiveState=${SVC_ACTIVE}, SubState=${SVC_SUB}, MainPID=${SVC_PID})"
    return 1
  fi
  if [[ "$SVC_PID" != "$first_pid" || "$SVC_START_MONO" != "$first_start" ]]; then
    err "service PID did not remain stable (${first_pid} -> ${SVC_PID})"
    return 1
  fi
  if [[ "$SVC_NRESTARTS" =~ ^[0-9]+$ && "$SVC_NRESTARTS" -gt 0 ]]; then
    err "service experienced restarts during stability check (NRestarts=${SVC_NRESTARTS})"
    return 1
  fi
  if [[ "$require_enabled" -eq 1 && "$SVC_UNIT_FILE_STATE" != "enabled" ]]; then
    err "expected ${UNIT_NAME} to be enabled (UnitFileState=${SVC_UNIT_FILE_STATE:-empty})"
    return 1
  fi

  log "Verified ${UNIT_NAME}: active/running, stable new PID=${first_pid}, fresh metrics.jsonl sample recorded."
  return 0
}

require_sudo_cmd() {
  command -v sudo >/dev/null 2>&1 || die "required command not found: sudo"
}

cmd_install() {
  extract_and_test_commit 1

  # Validate unit content and target-host accounts.
  validate_unit_file "$STAGED_UNIT" install \
    || die "staged unit ${REL_UNIT} at ${SHORT_COMMIT} failed config validation"
  getent passwd "$UNIT_USER" >/dev/null 2>&1 \
    || die "unit User=${UNIT_USER} does not exist on this host (adjust per README)"
  getent group "$UNIT_GROUP" >/dev/null 2>&1 \
    || die "unit Group=${UNIT_GROUP} does not exist on this host (adjust per README)"

  local cur_user cur_groups
  cur_user="$(id -un)"
  cur_groups=" $(id -Gn) "
  if [[ "$cur_user" != "$UNIT_USER" && "$cur_groups" != *" ${UNIT_GROUP} "* ]]; then
    die "current user '${cur_user}' is neither '${UNIT_USER}' nor in group '${UNIT_GROUP}'; cannot verify 0750/0640 metrics.jsonl"
  fi

  # Refuse to overwrite any existing or partial installation or drop-in override.
  [[ ! -e "$TARGET_DIR" && ! -L "$TARGET_DIR" ]] \
    || die "existing or partial installation found at ${TARGET_DIR}; refusing to overwrite (use 'update' or inspect/uninstall first)"
  [[ ! -e "$TARGET_SCRIPT" && ! -L "$TARGET_SCRIPT" ]] \
    || die "existing script found at ${TARGET_SCRIPT}; refusing to overwrite"
  [[ ! -e "$UNIT_PATH" && ! -L "$UNIT_PATH" ]] \
    || die "existing unit file found at ${UNIT_PATH}; refusing to overwrite (use 'update' or 'uninstall' first)"
  [[ ! -e "$DROPIN_DIR" && ! -L "$DROPIN_DIR" ]] \
    || die "drop-in directory exists at ${DROPIN_DIR}; refusing to install"

  local existing_wants
  existing_wants="$(find_wants_symlinks)"
  [[ -z "$existing_wants" ]] \
    || die "existing systemd wants symlink found (${existing_wants}); refusing to overwrite"

  read_service_state || die "failed to query systemd state for ${UNIT_NAME}"
  [[ "$SVC_LOAD" == "not-found" && -z "$SVC_FRAGMENT" ]] \
    || die "systemd already knows unit ${UNIT_NAME} (LoadState=${SVC_LOAD}, FragmentPath=${SVC_FRAGMENT}); refusing to overwrite"
  [[ -z "$SVC_DROPINS" ]] \
    || die "systemd drop-in overrides found for ${UNIT_NAME} (${SVC_DROPINS}); refusing to install"

  # Logs from a prior uninstall may legitimately exist; verify safety & readability.
  if [[ -e "$LOG_DIR" || -L "$LOG_DIR" ]]; then
    [[ ! -L "$LOG_DIR" && -d "$LOG_DIR" && -r "$LOG_DIR" && -x "$LOG_DIR" ]] \
      || die "existing log directory ${LOG_DIR} is not a readable directory"
    if [[ -e "$METRICS_FILE" || -L "$METRICS_FILE" ]]; then
      [[ ! -L "$METRICS_FILE" && -f "$METRICS_FILE" && -r "$METRICS_FILE" ]] \
        || die "existing ${METRICS_FILE} is not a readable regular file"
    fi
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[dry-run] Tests and pre-flight checks passed for ${SHORT_COMMIT} (User=${UNIT_USER}, Group=${UNIT_GROUP})."
    log "[dry-run] Would create ${TARGET_DIR} (0755), install ${TARGET_SCRIPT} (root:root 0755) and ${UNIT_PATH} (root:root 0644), run daemon-reload, enable --now ${UNIT_NAME}, and verify."
    log "[dry-run] No sudo executed and no production files modified."
    exit 0
  fi

  local pre_snap
  pre_snap="$(snapshot_metrics)" || die "failed to snapshot ${METRICS_FILE}"
  require_sudo_cmd

  local created_dir=0 created_script=0 created_unit=0 did_reload=0 did_enable=0
  rollback_install_and_fail() {
    local reason="$1"
    err "${reason}"
    err "Rolling back newly created install artifacts (preserving logs in ${LOG_DIR})..."
    if [[ "$did_enable" -eq 1 ]]; then
      sudo -n systemctl disable --now "$UNIT_NAME" || true
      sudo -n systemctl reset-failed "$UNIT_NAME" 2>/dev/null || true
    fi
    if [[ "$created_unit" -eq 1 ]]; then
      sudo -n rm -f -- "$UNIT_PATH" || true
    fi
    if [[ "$did_reload" -eq 1 || "$created_unit" -eq 1 ]]; then
      sudo -n systemctl daemon-reload || true
    fi
    if [[ "$created_script" -eq 1 ]]; then
      sudo -n rm -f -- "$TARGET_SCRIPT" || true
    fi
    if [[ "$created_dir" -eq 1 ]]; then
      sudo -n rmdir -- "$TARGET_DIR" || true
    fi
    err "Install rollback finished (exiting non-zero)."
    exit 1
  }

  log "Creating ${TARGET_DIR} (root:root 0755)..."
  sudo -n install -d -o root -g root -m 0755 -- "$TARGET_DIR" \
    || die "failed to create ${TARGET_DIR} (if sudo requires a password, run 'sudo -v' in this interactive terminal first); production untouched"
  created_dir=1

  log "Installing ${SHORT_COMMIT} monitor script atomically to ${TARGET_SCRIPT} (root:root 0755)..."
  install_atomic "$STAGED_SCRIPT" "$TARGET_SCRIPT" 0755 \
    || rollback_install_and_fail "failed to install ${TARGET_SCRIPT}"
  created_script=1

  log "Installing ${SHORT_COMMIT} systemd unit atomically to ${UNIT_PATH} (root:root 0644)..."
  install_atomic "$STAGED_UNIT" "$UNIT_PATH" 0644 \
    || rollback_install_and_fail "failed to install ${UNIT_PATH}"
  created_unit=1

  log "Reloading systemd and enabling/starting ${UNIT_NAME}..."
  sudo -n systemctl daemon-reload \
    || rollback_install_and_fail "systemctl daemon-reload failed"
  did_reload=1

  sudo -n systemctl enable --now "$UNIT_NAME" \
    || rollback_install_and_fail "systemctl enable --now ${UNIT_NAME} failed"
  did_enable=1

  if ! verify_after_restart "0" "0" "$pre_snap" 1; then
    rollback_install_and_fail "post-install verification failed for ${SHORT_COMMIT}"
  fi

  log "Install of ${SHORT_COMMIT} completed successfully."
}

cmd_update() {
  extract_and_test_commit 0

  # Pre-flight checks on existing deployment (read-only, no sudo).
  [[ -d "$TARGET_DIR" && ! -L "$TARGET_DIR" ]] \
    || die "target directory missing (${TARGET_DIR}); run 'manage.sh install' first"
  [[ -f "$TARGET_SCRIPT" && ! -L "$TARGET_SCRIPT" && -r "$TARGET_SCRIPT" ]] \
    || die "existing target script missing or unreadable: ${TARGET_SCRIPT}"
  [[ -d "$LOG_DIR" && ! -L "$LOG_DIR" && -r "$LOG_DIR" && -x "$LOG_DIR" ]] \
    || die "log directory missing or unreadable: ${LOG_DIR}"
  if [[ -e "$METRICS_FILE" && ! -r "$METRICS_FILE" ]]; then
    die "metrics log unreadable: ${METRICS_FILE}"
  fi

  read_service_state || die "failed to query systemd unit: ${UNIT_NAME}"
  [[ "$SVC_LOAD" == "loaded" ]] \
    || die "${UNIT_NAME} is not loaded (LoadState=${SVC_LOAD:-unknown}); run 'manage.sh install' first"

  local bytes_same=0
  if cmp -s "$STAGED_SCRIPT" "$TARGET_SCRIPT"; then
    bytes_same=1
  fi

  if [[ "$bytes_same" -eq 1 && "$FORCE" -eq 0 ]]; then
    if is_service_healthy; then
      log "Target ${TARGET_SCRIPT} already matches ${SHORT_COMMIT}; ${UNIT_NAME} is active (PID=${SVC_PID}). Skipping install and restart."
      exit 0
    fi
    die "target ${TARGET_SCRIPT} already matches ${SHORT_COMMIT}, but ${UNIT_NAME} is NOT healthy (ActiveState=${SVC_ACTIVE}, SubState=${SVC_SUB}, MainPID=${SVC_PID}); refusing automatic restart"
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    if [[ "$bytes_same" -eq 1 ]]; then
      log "[dry-run] Tests passed for ${SHORT_COMMIT}; target bytes match, but --force requested."
    else
      log "[dry-run] Tests passed for ${SHORT_COMMIT}; ${TARGET_SCRIPT} differs from commit."
    fi
    log "[dry-run] Would atomically install ${TARGET_SCRIPT} (root:root 0755) and restart ${UNIT_NAME} (current: ActiveState=${SVC_ACTIVE}, MainPID=${SVC_PID})."
    log "[dry-run] No sudo executed and no production files modified."
    exit 0
  fi

  cp -p -- "$TARGET_SCRIPT" "$BACKUP_SCRIPT" || die "failed to back up ${TARGET_SCRIPT}"
  local old_pid="$SVC_PID" old_start="$SVC_START_MONO" pre_snap
  pre_snap="$(snapshot_metrics)" || die "failed to snapshot ${METRICS_FILE}"

  require_sudo_cmd

  log "Installing ${SHORT_COMMIT} atomically to ${TARGET_SCRIPT} (root:root 0755)..."
  install_atomic "$STAGED_SCRIPT" "$TARGET_SCRIPT" 0755 \
    || die "atomic install failed (if sudo requires a password, run 'sudo -v' in this interactive terminal first); target left unchanged"

  rollback_update_and_fail() {
    local reason="$1"
    err "${reason}"
    err "Rolling back ${TARGET_SCRIPT} to previous version and attempting to recover ${UNIT_NAME}..."
    if ! install_atomic "$BACKUP_SCRIPT" "$TARGET_SCRIPT" 0755; then
      err "CRITICAL: failed to restore previous script to ${TARGET_SCRIPT}; manual intervention required!"
      exit 1
    fi
    local rb_pid="0" rb_start="0" rb_snap
    if read_service_state; then
      rb_pid="$SVC_PID"
      rb_start="$SVC_START_MONO"
    fi
    rb_snap="$(snapshot_metrics || printf '0|0|0|0|0|')"
    if sudo -n systemctl restart "$UNIT_NAME" && verify_after_restart "$rb_pid" "$rb_start" "$rb_snap" 0; then
      err "Rollback succeeded: previous script restored and ${UNIT_NAME} recovered (exiting non-zero)."
    else
      err "CRITICAL: previous script restored, but ${UNIT_NAME} failed recovery verification; check systemctl status / journalctl!"
    fi
    exit 1
  }

  log "Restarting ${UNIT_NAME}..."
  if ! sudo -n systemctl restart "$UNIT_NAME"; then
    rollback_update_and_fail "systemctl restart ${UNIT_NAME} failed"
  fi

  if ! verify_after_restart "$old_pid" "$old_start" "$pre_snap" 0; then
    rollback_update_and_fail "post-restart verification failed for ${SHORT_COMMIT}"
  fi

  log "Update to ${SHORT_COMMIT} completed successfully."
}

cmd_uninstall() {
  read_service_state || die "failed to query systemd unit: ${UNIT_NAME}"

  # Refuse drop-in overrides or third-party units.
  [[ -z "$SVC_DROPINS" ]] \
    || die "refusing uninstall: systemd drop-in override detected (${SVC_DROPINS})"
  [[ ! -e "$DROPIN_DIR" && ! -L "$DROPIN_DIR" ]] \
    || die "refusing uninstall: drop-in directory exists (${DROPIN_DIR})"

  if [[ ! -e "$UNIT_PATH" && ! -L "$UNIT_PATH" ]]; then
    if [[ -n "$SVC_FRAGMENT" || "$SVC_LOAD" != "not-found" ]]; then
      die "refusing uninstall: third-party unit detected (LoadState=${SVC_LOAD}, FragmentPath=${SVC_FRAGMENT})"
    fi
    die "managed unit is not installed (${UNIT_PATH} not found)"
  fi

  [[ -f "$UNIT_PATH" && ! -L "$UNIT_PATH" && -r "$UNIT_PATH" ]] \
    || die "refusing uninstall: ${UNIT_PATH} is not a regular readable file"
  if [[ -n "$SVC_FRAGMENT" && "$SVC_FRAGMENT" != "$UNIT_PATH" ]]; then
    die "refusing uninstall: active unit fragment (${SVC_FRAGMENT}) differs from managed path (${UNIT_PATH})"
  fi

  validate_unit_file "$UNIT_PATH" uninstall \
    || die "refusing uninstall: ${UNIT_PATH} does not match managed host-health-monitor unit"

  if [[ -e "$TARGET_SCRIPT" || -L "$TARGET_SCRIPT" ]]; then
    [[ -f "$TARGET_SCRIPT" && ! -L "$TARGET_SCRIPT" ]] \
      || die "refusing uninstall: ${TARGET_SCRIPT} is not a regular file"
  fi
  if [[ -e "$TARGET_DIR" || -L "$TARGET_DIR" ]]; then
    [[ -d "$TARGET_DIR" && ! -L "$TARGET_DIR" ]] \
      || die "refusing uninstall: ${TARGET_DIR} is not a regular directory"
  fi

  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[dry-run] Verified managed installation at ${UNIT_PATH} (ActiveState=${SVC_ACTIVE}, MainPID=${SVC_PID})."
    log "[dry-run] Would stop & disable ${UNIT_NAME}, remove ${UNIT_PATH}, daemon-reload, remove ${TARGET_SCRIPT} (if present), rmdir ${TARGET_DIR} if empty, and preserve ${LOG_DIR}."
    log "[dry-run] No sudo executed and no production files modified."
    exit 0
  fi

  local had_log_dir=0
  [[ -d "$LOG_DIR" ]] && had_log_dir=1

  require_sudo_cmd

  log "Stopping and disabling ${UNIT_NAME}..."
  sudo -n systemctl disable --now "$UNIT_NAME" \
    || die "failed to stop/disable ${UNIT_NAME} (if sudo requires a password, run 'sudo -v' in this interactive terminal first)"

  log "Removing managed unit ${UNIT_PATH}..."
  sudo -n rm -f -- "$UNIT_PATH" || die "failed to remove ${UNIT_PATH}"

  log "Reloading systemd..."
  sudo -n systemctl daemon-reload || die "systemctl daemon-reload failed"
  sudo -n systemctl reset-failed "$UNIT_NAME" 2>/dev/null || true

  if [[ -f "$TARGET_SCRIPT" && ! -L "$TARGET_SCRIPT" ]]; then
    log "Removing managed script ${TARGET_SCRIPT}..."
    sudo -n rm -f -- "$TARGET_SCRIPT" || die "failed to remove ${TARGET_SCRIPT}"
  fi

  if [[ -d "$TARGET_DIR" && ! -L "$TARGET_DIR" ]]; then
    if [[ -z "$(ls -A "$TARGET_DIR")" ]]; then
      log "Removing empty install directory ${TARGET_DIR}..."
      sudo -n rmdir -- "$TARGET_DIR" || die "failed to remove empty directory ${TARGET_DIR}"
    else
      log "Preserving non-empty ${TARGET_DIR} (contains non-managed files)."
    fi
  fi

  # Final-state verification.
  [[ ! -e "$UNIT_PATH" && ! -L "$UNIT_PATH" ]] \
    || die "uninstall verification failed: ${UNIT_PATH} still exists"
  [[ ! -e "$TARGET_SCRIPT" && ! -L "$TARGET_SCRIPT" ]] \
    || die "uninstall verification failed: ${TARGET_SCRIPT} still exists"

  local leftover_wants
  leftover_wants="$(find_wants_symlinks)"
  [[ -z "$leftover_wants" ]] \
    || die "uninstall verification failed: leftover wants symlink (${leftover_wants})"

  read_service_state || die "uninstall verification failed: unable to query ${UNIT_NAME}"
  [[ "$SVC_LOAD" == "not-found" ]] \
    || die "uninstall verification failed: LoadState=${SVC_LOAD} (expected not-found)"
  [[ "$SVC_ACTIVE" == "inactive" ]] \
    || die "uninstall verification failed: ActiveState=${SVC_ACTIVE} (expected inactive)"
  [[ "$SVC_PID" == "0" ]] \
    || die "uninstall verification failed: MainPID=${SVC_PID} (expected 0)"

  if [[ "$had_log_dir" -eq 1 ]]; then
    [[ -d "$LOG_DIR" ]] \
      || die "uninstall verification failed: ${LOG_DIR} was unexpectedly removed"
  fi

  log "Uninstall completed and verified (service inactive/not-found; managed files removed; ${LOG_DIR} preserved)."
}

case "$SUBCMD" in
  install) cmd_install ;;
  update) cmd_update ;;
  uninstall) cmd_uninstall ;;
esac
