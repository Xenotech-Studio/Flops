#!/usr/bin/env bash
set -e
%%FETCH%%
CHANNEL="stable"
for arg in "$@"; do
  case "$arg" in
    --beta) CHANNEL="beta" ;;
    --stable) CHANNEL="stable" ;;
    -h|--help)
      echo "Flops CLI installer"
      echo "Usage: bash flops-install.sh [--beta|--stable]"
      echo "  --beta     install latest beta (uploaded but not yet published)"
      echo "  --stable   install latest published (default)"
      exit 0
      ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done
echo "Flops CLI installer ($CHANNEL)"
echo "API: $API_BASE"
OS="$(uname -s)"
case "${OS}" in
  Linux*) OS_TYPE=linux ;;
  Darwin*) OS_TYPE=darwin ;;
  *) echo "Unsupported OS: ${OS} (only Linux / macOS for this script)" >&2; exit 1 ;;
esac
ARCH="$(uname -m)"
case "${ARCH}" in
  x86_64|amd64) ARCH_TAG=x64 ;;
  arm64|aarch64) ARCH_TAG=arm64 ;;
  *) echo "Unsupported architecture: ${ARCH}" >&2; exit 1 ;;
esac
VARIANT="${OS_TYPE}-${ARCH_TAG}"
META_PATH="/api/cli/meta/$VARIANT"
if [ "$CHANNEL" = "beta" ]; then
  META_PATH="/api/cli/meta-beta/$VARIANT"
fi
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
fetch_install "$META_PATH" "$TMP" 30 || {
  echo "Flops: could not fetch $CHANNEL release metadata for $VARIANT" >&2
  exit 1
}
META_JSON=$(cat "$TMP")
ARCH_EXT=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('archive_ext',''))")
if [ "$ARCH_EXT" != "tar.gz" ] && [ "$ARCH_EXT" != "tgz" ]; then
  echo "当前 ${CHANNEL} 包格式为 ${ARCH_EXT:-unknown}，请从网页下载压缩包手动解压。" >&2
  echo "元数据: $META_JSON" >&2
  exit 1
fi
VERSION=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('version',''))")
PKG_PATH=$(python3 -c 'import json, sys, urllib.parse as u
release = json.load(sys.stdin)
print("/api/cli/download/" + "/".join(u.quote(value, safe="") for value in
      (release["version"], sys.argv[1], release["filename"])))' "$VARIANT" < "$TMP")
fetch_install "$PKG_PATH" "$TMP" 900
DEST_PARENT="$HOME/.local/share/flops-cli/versions"
mkdir -p "$DEST_PARENT"
# BEGIN ARCHIVE INSTALL
# Use a fresh directory even for a reinstall; never delete an existing version.
case "$VERSION" in
  ""|*[!a-zA-Z0-9._-]*|.|..) echo "Invalid release version" >&2; exit 1 ;;
esac
INSTALL_DIR=$(mktemp -d "$DEST_PARENT/${VERSION}.XXXXXXXX")
TOP=$(python3 - "$TMP" "$INSTALL_DIR" "$VARIANT" <<'PY_ARCHIVE'
import os, pathlib, posixpath, sys, tarfile
archive, destination, variant = sys.argv[1:]
root = pathlib.Path(destination).resolve()
expected = "flops-headless-" + variant
with tarfile.open(archive, "r:gz") as tar:
    entries = []
    names = set()
    links = set()
    for member in tar.getmembers():
        parts = pathlib.PurePosixPath(member.name).parts
        if member.name.startswith("/") or ".." in parts:
            raise SystemExit("Unsafe archive path: " + member.name)
        if any(p == "__MACOSX" or p.startswith("._") for p in parts):
            continue
        name = posixpath.normpath(member.name)
        if name == "." and member.isdir():
            continue
        if name.split("/")[0] != expected or name in names:
            raise SystemExit("Unexpected or duplicate archive entry: " + name)
        if not (member.isdir() or member.isfile() or member.issym()):
            raise SystemExit("Unsupported archive entry: " + name)
        if member.issym():
            target = posixpath.normpath(posixpath.join(posixpath.dirname(name), member.linkname))
            if member.linkname.startswith("/") or target.split("/")[0] != expected:
                raise SystemExit("Non-portable archive symlink: " + name)
            links.add(name)
        names.add(name)
        entries.append((member, name))
    # Files must not be written through symlink parents (regardless of order).
    for member, name in entries:
        if any(str(p) in links for p in pathlib.PurePosixPath(name).parents):
            raise SystemExit("Archive entry has symlink parent: " + name)
    # Explicit extraction avoids platform/version-dependent tar extraction filters.
    for member, name in entries:
        out = root / name
        out.parent.mkdir(parents=True, exist_ok=True)
        if member.isdir():
            out.mkdir(exist_ok=True)
        elif member.isfile():
            import shutil
            with tar.extractfile(member) as source, out.open("xb") as target:
                shutil.copyfileobj(source, target)
            out.chmod(member.mode & 0o777)
    for member, name in entries:
        if member.issym():
            (root / name).symlink_to(member.linkname)
    for name in links:
        try:
            (root / name).resolve(strict=True).relative_to(root / expected)
        except (OSError, ValueError, RuntimeError):
            raise SystemExit("Broken or escaping archive symlink: " + name)
    entry = root / expected / "bin/flops"
    if not entry.is_file() or not os.access(entry, os.X_OK):
        raise SystemExit("Archive is missing executable bin/flops")
print(expected)
PY_ARCHIVE
)
INST_ROOT="$INSTALL_DIR/$TOP"
# END ARCHIVE INSTALL
mkdir -p "$HOME/.local/bin"
ln -sf "$INST_ROOT/bin/flops" "$HOME/.local/bin/flops"
echo "Installed Flops CLI ${VERSION} (${CHANNEL}) to $INST_ROOT"
echo "Symlink: $HOME/.local/bin/flops"

# 把 ~/.local/bin 写进 shell rc(幂等)。macOS 默认不含此目录,且默认 shell 为 zsh。
ensure_path_in_rc() {
  local rc="$1"
  local line="$2"
  [ -n "$rc" ] || return 0
  # 已含该行则跳过(认 marker 注释即可,不重复追加)
  if [ -f "$rc" ] && grep -q 'flops-cli PATH' "$rc"; then
    return 0
  fi
  mkdir -p "$(dirname "$rc")"
  {
    echo ''
    echo '# flops-cli PATH'
    echo "$line"
  } >> "$rc"
  echo "Added ~/.local/bin to PATH in $rc"
}

if [[ ":$PATH:" == *":$HOME/.local/bin:"* ]]; then
  : # 已在 PATH 中,无需改 rc
else
  # 用户当前 shell;登录 shell 可能与执行本脚本的 bash 不同
  CUR_SHELL="$(basename "${SHELL:-}")"
  case "$CUR_SHELL" in
    zsh)
      RC_TOUCHED="${ZDOTDIR:-$HOME}/.zshrc"; RC_LINE='export PATH="$HOME/.local/bin:$PATH"' ;;
    bash)
      if [ "$OS_TYPE" = "darwin" ]; then
        RC_TOUCHED="$HOME/.bash_profile"
      else
        RC_TOUCHED="$HOME/.bashrc"
      fi
      RC_LINE='export PATH="$HOME/.local/bin:$PATH"' ;;
    fish)
      RC_TOUCHED="$HOME/.config/fish/config.fish"; RC_LINE='set -gx PATH $HOME/.local/bin $PATH' ;;
    *)
      # 未知 shell:同时兜底 zsh(mac 默认)与 bash
      if [ "$OS_TYPE" = "darwin" ]; then
        RC_TOUCHED="$HOME/.zshrc"
      else
        RC_TOUCHED="$HOME/.bashrc"
      fi
      RC_LINE='export PATH="$HOME/.local/bin:$PATH"' ;;
  esac
  echo ""
  echo "# 当前会话立即生效:"
  echo "export PATH=\"\$HOME/.local/bin:\$PATH\""
  ensure_path_in_rc "$RC_TOUCHED" "$RC_LINE"
  export PATH="$HOME/.local/bin:$PATH"
  echo "本次终端已可直接使用 flops;已自动写入 $RC_TOUCHED（幂等）。"
  echo "# 若需手动追加，可复制执行:"
  echo "echo '$RC_LINE' >> $RC_TOUCHED"
fi
