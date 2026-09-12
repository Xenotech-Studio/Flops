#!/usr/bin/env bash
set -e
API_BASE="%%API_BASE%%"
CHANNEL="stable"
for arg in "$@"; do
  case "$arg" in
    --beta) CHANNEL="beta" ;;
    --stable) CHANNEL="stable" ;;
    -h|--help)
      echo "Flops CLI installer"
      echo "Usage: curl -fsSL '$API_BASE/api/cli/install' | bash [-s -- --beta]"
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
if [ "$CHANNEL" = "beta" ]; then
  META_URL="$API_BASE/api/cli/meta-beta/$VARIANT"
  PKG_URL="$API_BASE/api/cli/latest-beta/$VARIANT"
else
  META_URL="$API_BASE/api/cli/meta/$VARIANT"
  PKG_URL="$API_BASE/api/cli/latest/$VARIANT"
fi
META_JSON=$(curl -fsSL "$META_URL") || {
  if [ "$CHANNEL" = "beta" ]; then
    echo "当前 ${VARIANT} 没有可装的 beta 版本（尚未上传，或最新 beta 已被发布为 stable）。" >&2
    echo "去掉 --beta 可装 stable。" >&2
  else
    echo "当前 ${VARIANT} 没有已发布的 stable 版本。" >&2
  fi
  exit 1
}
ARCH_EXT=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('archive_ext',''))")
if [ "$ARCH_EXT" != "tar.gz" ]; then
  echo "当前 ${CHANNEL} 包格式为 ${ARCH_EXT:-unknown}，请从网页下载压缩包手动解压。" >&2
  echo "元数据: $META_JSON" >&2
  exit 1
fi
VERSION=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('version',''))")
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
curl -fSL "$PKG_URL" -o "$TMP"
DEST_PARENT="$HOME/.local/share/flops-cli/versions"
mkdir -p "$DEST_PARENT"
rm -rf "$DEST_PARENT/$VERSION"
mkdir -p "$DEST_PARENT/$VERSION"
tar -xzf "$TMP" -C "$DEST_PARENT/$VERSION"
TOP=$(tar -tzf "$TMP" | head -1 | sed 's|/.*||')
INST_ROOT="$DEST_PARENT/$VERSION/$TOP"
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
