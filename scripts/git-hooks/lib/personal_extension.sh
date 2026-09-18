#!/usr/bin/env bash
# 已注册的个人钩子扩展点。由各 hook source；调用方决定是否重定向 stdin。

FLOPS_HOOKS_EXTFILE_KEY='flops.hooks.extfile'

flops_personal_hook_problem() {
  local kind="$1" message="$2"
  if [ "$kind" = 'gate' ]; then
    echo "✗ 个人钩子扩展配置无效（${FLOPS_HOOKS_EXTFILE_KEY}）：${message}" >&2
    return 1
  fi
  echo "! 个人钩子扩展配置无效（${FLOPS_HOOKS_EXTFILE_KEY}）：${message}；已跳过个人扩展。" >&2
  return 0
}

# $1=hook event; $2=gate|post; 后续参数原样传给个人扩展。
# stdin 由调用 hook 保留或重定向：只有 pre-push / post-rewrite 需要可重放快照。
flops_run_personal_hook() {
  local event="$1" kind="$2" values ext rc
  shift 2

  # 同一事件从个人分发器回调仓库 hook 时，不再次进入个人层。
  [ "${FLOPS_PERSONAL_HOOK_ACTIVE:-}" = "$event" ] && return 0

  values="$(git config --local --get-all "$FLOPS_HOOKS_EXTFILE_KEY" 2>/dev/null)"
  rc=$?
  if [ "$rc" -eq 1 ]; then
    return 0
  fi
  if [ "$rc" -ne 0 ]; then
    flops_personal_hook_problem "$kind" '无法读取本地配置（当前值：<unreadable>）'
    return $?
  fi
  case "$values" in
    *$'\n'*)
      flops_personal_hook_problem "$kind" "配置含多个值（当前值：$values）"
      return $?
      ;;
  esac
  ext="$values"
  # 绝对路径判定同时接受 POSIX（/...）与 Windows 盘符（C:\... / C:/...）两种写法：
  # Windows 上 hook 由 Git Bash（MSYS2）执行，用户在 Windows 侧写 git config 时
  # 天然填 C:\Users\...，MSYS 的 test/exec 也直接认盘符路径，只认 /* 会把合法配置
  # 整层判哑（gate 类连提交都拦）。UNC（\\server\...）不在支持范围内。
  case "$ext" in
    /*) ;;
    [A-Za-z]:/*) ;;
    [A-Za-z]:\\*) ;;
    *)
      flops_personal_hook_problem "$kind" "必须是绝对路径（当前值：$ext）"
      return $?
      ;;
  esac
  # -x 在 Git Bash 下同样可靠：MSYS2/Git for Windows 默认 fstab 是 noacl 挂载，
  # 执行位不看 NTFS ACL，而是按 Cygwin 启发式给——首两字节为 #!（或 MZ）、或后缀
  # .exe/.com 即视为可执行。个人扩展必然是带 shebang 的脚本或 exe，两种情况都命中；
  # 不命中的文件 exec 本身也跑不起来，所以这里不放宽，保留清晰报错。
  if [ ! -f "$ext" ] || [ ! -x "$ext" ]; then
    flops_personal_hook_problem "$kind" "不是可执行常规文件（当前值：$ext）"
    return $?
  fi

  # 在子 shell exec，既让递归护栏传给个人层及其子进程，也在返回后继续仓库检查。
  (
    FLOPS_PERSONAL_HOOK_ACTIVE="$event"
    export FLOPS_PERSONAL_HOOK_ACTIVE
    exec "$ext" "$event" "$@"
  )
  rc=$?
  if [ "$rc" -eq 0 ]; then
    return 0
  fi
  if [ "$kind" = 'gate' ]; then
    return "$rc"
  fi
  echo "! 个人钩子扩展 ${event} 退出码 ${rc}；已继续仓库 post hook。" >&2
  return 0
}
