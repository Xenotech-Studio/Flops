#!/usr/bin/env bash
# pyright strict 类型门槛，覆盖范围见 pyrightconfig.strict.json 的 include。
#
# 本地 pre-commit 钩子（scripts/git-hooks/pre-commit）与 GitHub Actions
# （.github/workflows/strict-types.yml）共用这一份脚本——改检查逻辑
# 只改这一处，两边永远同步。范围随 include 逐步扩大，两边不需要跟着改。
#
# 首次使用需要先跑一次 `npm install`（在仓库根目录），把 pyright 固定版本
# 拉进 node_modules。之后本脚本不碰网络，只调本地二进制。
set -euo pipefail

# FLOPS_CHECK_ROOT：pre-commit 钩子把暂存区导出到临时目录后，用它指定检查根目录
# （那里不是 git 工作树，rev-parse 会失败）。平时不设，就是仓库根。
repo_root="${FLOPS_CHECK_ROOT:-$(git rev-parse --show-toplevel)}"
cd "$repo_root"

pyright_bin="node_modules/.bin/pyright"
if [ ! -x "$pyright_bin" ]; then
    echo "✗ 未找到 $pyright_bin —— 先在仓库根目录跑一次: npm install" >&2
    exit 1
fi

python_bin="$(command -v python3)"

"$pyright_bin" --project pyrightconfig.strict.json --pythonpath "$python_bin"
