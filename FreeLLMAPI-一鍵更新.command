#!/bin/zsh
set -u
SCRIPT_DIR="${0:A:h}"
python3 -B "$SCRIPT_DIR/scripts/local-update/updater.py" --repo "$SCRIPT_DIR" "$@"
result=$?
if [[ -t 0 ]]; then
  printf '\n按 Enter 關閉視窗。'
  read -r reply
fi
exit "$result"
