#!/usr/bin/env bash
# Bootstrap a repeatable local/cloud CI environment for Flops without requiring root.
#
# Safe for BOTH cloud agent microVMs and individual local developers (macOS / Linux):
# - Installs Python deps into an isolated venv ($FLOPS_CI_VENV, default ~/.venvs/flops).
# - Never overwrites an existing config.py or global git/shell config unless opted in.
# - Uses system redis-server if present; on Linux x86_64 without root, extracts a
#   user-space redis-server binary into ~/.local/bin/redis-server.
# - Pinned package versions match .github/workflows/strict-types.yml so local pyright
#   strict matches GitHub Actions CI.
#
# Usage:
#   bash scripts/setup_local_ci.sh                      # local developer (non-invasive)
#   bash scripts/setup_local_ci.sh --persist-bashrc --https-submodules   # cloud VM
set -euo pipefail

PERSIST_BASHRC=0
HTTPS_SUBMODULES=0
SKIP_SUBMODULES=0

for arg in "$@"; do
  case "$arg" in
    --persist-bashrc) PERSIST_BASHRC=1 ;;
    --https-submodules) HTTPS_SUBMODULES=1 ;;
    --skip-submodules) SKIP_SUBMODULES=1 ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

VENV_DIR="${FLOPS_CI_VENV:-$HOME/.venvs/flops}"
LOCAL_BIN="${FLOPS_LOCAL_BIN:-$HOME/.local/bin}"
DEV_KEYS_DIR="${FLOPS_DEV_KEYS_DIR:-$HOME/.local/flops-dev-keys}"
DAD2026_KEY_DIR="$DEV_KEYS_DIR/dad2026"
TRANSPORT_KEY_PATH="$DEV_KEYS_DIR/transport-private.pem"

mkdir -p "$LOCAL_BIN" "$DEV_KEYS_DIR" "$DAD2026_KEY_DIR"
export PATH="$VENV_DIR/bin:$LOCAL_BIN:$PATH"

# 1. Enable repository git hooks locally (if not already configured).
if [ -z "$(git config --local --get core.hooksPath || true)" ]; then
  git config --local core.hooksPath scripts/git-hooks
  echo "✓ Enabled repo git hooks (core.hooksPath = scripts/git-hooks)"
fi

# 2. Optional HTTPS rewrite for SSH submodule URLs (cloud VMs without SSH keys).
if [ "$HTTPS_SUBMODULES" -eq 1 ]; then
  git config --global url."https://github.com/".insteadOf "git@github.com:"
fi

# 3. Initialize backend + CI-required submodules (best-effort for optional private ones).
if [ "$SKIP_SUBMODULES" -eq 0 ]; then
  SUBMODULES=(
    backend/flops_agent
    backend/infra/flow_upload
    backend/subsystems/user_system
    FlopsWeb/src/flowdoc-editor-core
    FlopsWeb/src/flops-chat-ui
    FlopsWeb/src/flowtask-core
    FlopsDesktop
  )
  for sub in "${SUBMODULES[@]}"; do
    if [ -e "$sub/.git" ]; then
      continue
    fi
    echo "→ Initializing submodule: $sub"
    if git submodule update --init "$sub" >/dev/null 2>&1; then
      echo "✓ Submodule ready: $sub"
    elif git -c url.https://github.com/.insteadOf=git@github.com: submodule update --init "$sub" >/dev/null 2>&1; then
      echo "✓ Submodule ready (via HTTPS): $sub"
    else
      echo "! Skipped inaccessible submodule: $sub (grant repo access if needed)" >&2
    fi
  done
fi

# 4. Create isolated Python 3.10 venv and install CI-pinned + runtime test packages.
PYTHON_PACKAGES=(
  # Matches .github/workflows/strict-types.yml
  "fastapi==0.115.6"
  "httpx==0.28.1"
  "cryptography==49.0.0"
  "redis==5.0.1"
  "litellm==1.81.15"
  "playwright==1.55.0"
  "beautifulsoup4==4.13.4"
  "tencentcloud-sdk-python-wsa"
  "tencentcloud-sdk-python-captcha"
  "tencentcloud-sdk-python-ses"
  "tencentcloud-sdk-python-sms"
  "Pillow==10.4.0"
  "typing_extensions==4.15.0"
  "websockets==13.1"
  "zhdate==0.1"
  "aiohttp==3.10.10"
  "orjson==3.10.7"
  "PyJWT==2.10.1"
  "uvicorn==0.32.1"
  "pytest==9.1.1"
  # Runtime dependencies for pytest & golden harnesses (user_system / flow_upload / FastAPI)
  "argon2-cffi"
  "srptools>=1.0.1,<2"
  "cos-python-sdk-v5"
  "python-multipart"
  "pytest-asyncio"
  "websocket-client"
)

if command -v uv >/dev/null 2>&1; then
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "→ Creating Python 3.10 venv via uv at $VENV_DIR"
    uv venv --python 3.10 "$VENV_DIR"
  fi
  echo "→ Installing pinned Python packages via uv"
  uv pip install --python "$VENV_DIR/bin/python" "${PYTHON_PACKAGES[@]}"
  if [ -f "$REPO_ROOT/backend/flops_agent/pyproject.toml" ]; then
    uv pip install --python "$VENV_DIR/bin/python" --no-deps -e "$REPO_ROOT/backend/flops_agent"
  fi
else
  if [ ! -x "$VENV_DIR/bin/python" ]; then
    PY_BIN="$(command -v python3.10 || command -v python3)"
    echo "→ Creating Python venv via $PY_BIN at $VENV_DIR"
    "$PY_BIN" -m venv "$VENV_DIR"
  fi
  echo "→ Installing pinned Python packages via pip"
  "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check "${PYTHON_PACKAGES[@]}"
  if [ -f "$REPO_ROOT/backend/flops_agent/pyproject.toml" ]; then
    "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --no-deps -e "$REPO_ROOT/backend/flops_agent"
  fi
fi

# 5. Ensure redis-server is available for isolated test sandboxes.
if command -v redis-server >/dev/null 2>&1; then
  echo "✓ redis-server already available: $(command -v redis-server)"
else
  OS_NAME="$(uname -s)"
  ARCH_NAME="$(uname -m)"
  if [ "$OS_NAME" = "Linux" ] && [ "$ARCH_NAME" = "x86_64" ]; then
    echo "→ Installing user-space redis-server into $LOCAL_BIN/redis-server"
    "$VENV_DIR/bin/python" - "$LOCAL_BIN/redis-server" <<'PY'
import io, json, os, stat, sys, urllib.request, zipfile

out_path = sys.argv[1]
meta = json.loads(urllib.request.urlopen("https://pypi.org/pypi/redis-server/json", timeout=30).read())
url = next(
    u["url"] for u in meta["urls"]
    if "cp39" in u["filename"] and "manylinux" in u["filename"] and "x86_64" in u["filename"]
)
data = urllib.request.urlopen(url, timeout=60).read()
with zipfile.ZipFile(io.BytesIO(data)) as zf:
    member = next(n for n in zf.namelist() if n.endswith("/redis-server"))
    with open(out_path, "wb") as f:
        f.write(zf.read(member))
os.chmod(out_path, os.stat(out_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
PY
    echo "✓ Installed user-space redis-server: $("$LOCAL_BIN/redis-server" --version)"
  elif [ "$OS_NAME" = "Darwin" ]; then
    echo "! redis-server not found. Install it with: brew install redis" >&2
  else
    echo "! redis-server not found on $OS_NAME/$ARCH_NAME; install redis-server manually to run tests." >&2
  fi
fi

# 6. Install root Node tooling (pinned pyright) for scripts/check_strict_types.sh.
if [ ! -x "$REPO_ROOT/node_modules/.bin/pyright" ] || [ "$REPO_ROOT/package-lock.json" -nt "$REPO_ROOT/node_modules/.bin/pyright" ]; then
  if command -v npm >/dev/null 2>&1; then
    echo "→ Installing root npm tooling (pyright)"
    npm ci --no-audit --no-fund
  else
    echo "! npm not found; install Node.js/npm and run 'npm ci' for pyright strict checks." >&2
  fi
fi

# 7. Generate disposable local-dev RSA keypairs (never committed, outside repo).
"$VENV_DIR/bin/python" - "$DAD2026_KEY_DIR" "$TRANSPORT_KEY_PATH" <<'PY'
import sys
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

dad_dir = Path(sys.argv[1])
transport_path = Path(sys.argv[2])

dad_priv = dad_dir / "dad2026_priv.pem"
dad_pub = dad_dir / "dad2026_pub.pem"
if not dad_priv.exists() or not dad_pub.exists():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    dad_priv.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    dad_pub.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    dad_priv.chmod(0o600)

if not transport_path.exists():
    tkey = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    transport_path.write_bytes(
        tkey.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    transport_path.chmod(0o600)
PY

# 8. Seed gitignored config.py ONLY if absent (never touch a developer's real config.py).
if [ ! -f "$REPO_ROOT/config.py" ]; then
  echo "→ Seeding local dev config.py from config_sample.py"
  cp "$REPO_ROOT/config_sample.py" "$REPO_ROOT/config.py"
  "$VENV_DIR/bin/python" - "$REPO_ROOT/config.py" "$TRANSPORT_KEY_PATH" <<'PY'
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
tkey = sys.argv[2]
text = cfg_path.read_text(encoding="utf-8")
marker = 'FLOPS_TRANSPORT_PRIVATE_KEY_PATH: str = ""'
if marker in text:
    text = text.replace(marker, f'FLOPS_TRANSPORT_PRIVATE_KEY_PATH: str = "{tkey}"', 1)
if "SUSPEND_RESUME_USER_INPUT" not in text:
    text = text.rstrip() + "\n\nSUSPEND_RESUME_USER_INPUT = True\n"
cfg_path.write_text(text, encoding="utf-8")
PY
else
  echo "✓ Preserving existing config.py"
fi

# 9. Persist PATH/env into ~/.bashrc only when explicitly requested (cloud VM mode).
PATH_LINE="export PATH=\"$VENV_DIR/bin:$LOCAL_BIN:\$PATH\""
DAD_LINE="export FLOPS_DAD2026_KEY_DIR=\"$DAD2026_KEY_DIR\""

if [ "$PERSIST_BASHRC" -eq 1 ]; then
  touch "$HOME/.bashrc"
  sed -i '/case \$- in/,/esac/d' "$HOME/.bashrc" 2>/dev/null || true
  grep -qxF "$PATH_LINE" "$HOME/.bashrc" || echo "$PATH_LINE" >> "$HOME/.bashrc"
  grep -qxF "$DAD_LINE" "$HOME/.bashrc" || echo "$DAD_LINE" >> "$HOME/.bashrc"
  echo "✓ Persisted PATH and FLOPS_DAD2026_KEY_DIR to ~/.bashrc"
else
  cat <<EOF

✓ Local CI environment is ready. Activate it in your current shell with:
  $PATH_LINE
  $DAD_LINE

Then verify with:
  python scripts/check_test_database_isolation.py
  bash scripts/check_strict_types.sh
  python scripts/check_doc_refs.py
  python scripts/check_overrides.py
  python scripts/check_layers.py
  python backend/tests/steward_golden_harness.py --check
  python backend/tests/server_golden_harness.py --check
EOF
fi
