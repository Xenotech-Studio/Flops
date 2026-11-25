#!/usr/bin/env bash
# Git for Windows（MSYS2）下的钩子兼容设置。由各 hook source；设置 FLOPS_ON_WINDOWS=1|0。

case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) FLOPS_ON_WINDOWS=1 ;;
  *) FLOPS_ON_WINDOWS=0 ;;
esac

if [ "$FLOPS_ON_WINDOWS" = 1 ]; then
  # MSYS 默认把 ln -s 退化成整目录复制，复制子模块（含 node_modules）会失败；要求原生软链（需开启开发者模式）。
  export MSYS="${MSYS:+$MSYS }winsymlinks:nativestrict"
  # Windows 上 Python 默认按本地代码页读写文件和 stdout，检查脚本碰到中文就会编码失败。
  export PYTHONUTF8=1
fi
