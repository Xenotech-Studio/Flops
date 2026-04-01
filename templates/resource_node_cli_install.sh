#!/usr/bin/env bash
set -e
API_BASE="%%API_BASE%%"
echo "FlopsResourceNode CLI installer"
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
META_JSON=$(curl -fsSL "$API_BASE/api/resource-node-cli/meta/$VARIANT")
ARCH_EXT=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('archive_ext',''))")
if [ "$ARCH_EXT" != "tar.gz" ]; then
  echo "当前已发布包格式为 ${ARCH_EXT:-unknown}，请从网页下载压缩包手动解压。" >&2
  echo "元数据: $META_JSON" >&2
  exit 1
fi
VERSION=$(echo "$META_JSON" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('version',''))")
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
curl -fSL "$API_BASE/api/resource-node-cli/latest/$VARIANT" -o "$TMP"
DEST_PARENT="$HOME/.local/share/frn-cli/versions"
mkdir -p "$DEST_PARENT"
rm -rf "$DEST_PARENT/$VERSION"
mkdir -p "$DEST_PARENT/$VERSION"
tar -xzf "$TMP" -C "$DEST_PARENT/$VERSION"
TOP=$(tar -tzf "$TMP" | head -1 | sed 's|/.*||')
INST_ROOT="$DEST_PARENT/$VERSION/$TOP"
mkdir -p "$HOME/.local/bin"
ln -sf "$INST_ROOT/bin/frn" "$HOME/.local/bin/frn"
echo "Installed FlopsResourceNode CLI to $INST_ROOT"
echo "Symlink: $HOME/.local/bin/frn"
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  echo 'Tip: add  export PATH="$HOME/.local/bin:$PATH"  to your shell rc.'
fi
