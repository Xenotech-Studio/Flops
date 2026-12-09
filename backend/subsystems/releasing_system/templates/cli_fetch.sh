fetch_install() {
  local path="$1" output="$2" limit="$3" rc
  if curl -q -fLsS --proto '=https' --proto-redir '=https' --connect-timeout 5 --max-time "$limit" -o "$output" "$API_BASE$path"; then
    return 0
  else
    rc=$?
  fi
  case "$rc" in
    5|6|7|18|28|52|55|56)
      if [ -n "$RELAY_BASE" ]; then
        echo "Flops: download interrupted, trying $RELAY_BASE" >&2
        curl -q -fLsS --proto '=https' --proto-redir '=https' --connect-timeout 5 --max-time "$limit" -o "$output" "$RELAY_BASE$path"
        return $?
      fi ;;
  esac
  return "$rc"
}
