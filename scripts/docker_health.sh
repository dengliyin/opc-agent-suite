#!/usr/bin/env bash
set -euo pipefail

LABELS=("控制台" "脚本解析" "脚本产出" "脚本适配" "片段产出与合成" "成品管理" "AI＋实拍混剪" "配音" "脚本创作与适配")
PORTS=(8888 9992 9993 9994 9995 9996 10000 10004 10006)
PATHS=("health" "health" "health" "health" "health" "health" "health" "health" "health")

FAILED=0
for index in "${!PORTS[@]}"; do
  url="http://127.0.0.1:${PORTS[$index]}/${PATHS[$index]}"
  if status="$(curl -L -sS -o /dev/null -w '%{http_code}' --max-time 30 "$url")" && [[ "$status" =~ ^2 ]]; then
    printf 'OK    %-20s %s (%s)\n' "${LABELS[$index]}" "$url" "$status"
  else
    printf 'FAIL  %-20s %s\n' "${LABELS[$index]}" "$url"
    FAILED=1
  fi
done

exit "$FAILED"
