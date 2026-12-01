#!/usr/bin/env bash
set -euo pipefail

CONF="${HOME}/.config/rclone/rclone.conf"

has_conf() { [[ -s "$CONF" ]]; }

detect_remote() {
  if [[ -n "${RCLONE_REMOTE:-}" ]]; then
    printf '%s' "$RCLONE_REMOTE"
    return 0
  fi
  if has_conf; then
    local first
    first="$(grep -E '^\[[^]]+\]' "$CONF" | head -n1 | tr -d '[]\r ' || true)"
    if [[ -n "$first" ]]; then
      printf '%s' "$first"
      return 0
    fi
  fi
  printf '%s' "gdrive"
}

cmd_setup() {
  if [[ -z "${RCLONE_CONF:-}" ]]; then
    exit 0
  fi
  if ! command -v rclone >/dev/null 2>&1; then
    curl -fsSL https://rclone.org/install.sh | sudo bash >/dev/null 2>&1
  fi
  mkdir -p "$(dirname "$CONF")"
  printf '%s\n' "$RCLONE_CONF" > "$CONF"
  chmod 600 "$CONF"
}

cmd_fetch() {
  local id="$1" out="$2"
  local remote
  remote="$(detect_remote)"
  mkdir -p "$(dirname "$out")"
  if has_conf; then
    local tmpd
    tmpd="$(mktemp -d)"
    rclone backend copyid "${remote}:" "$id" "$tmpd/" --retries 5 --low-level-retries 10 >/dev/null 2>&1
    local f
    f="$(find "$tmpd" -type f | head -n1)"
    [[ -n "$f" ]] || { rm -rf "$tmpd"; exit 1; }
    mv "$f" "$out"
    rm -rf "$tmpd"
  else
    curl -fsSL -o "$out" "https://drive.usercontent.google.com/download?id=${id}&export=download&confirm=t"
  fi
  local size
  size=$(stat -c %s "$out")
  if [[ "$size" -eq 0 ]] || head -c 200 "$out" | grep -qi '<html'; then
    exit 1
  fi
}

cmd_fetch_in_folder() {
  local folder_id="$1" name="$2" out="$3"
  local remote
  remote="$(detect_remote)"
  has_conf || exit 1
  mkdir -p "$(dirname "$out")"
  rclone copyto "${remote}:${name}" "$out" --drive-root-folder-id "$folder_id" \
    --retries 5 --low-level-retries 10 >/dev/null 2>&1
  local size
  size=$(stat -c %s "$out")
  [[ "$size" -gt 0 ]] || exit 1
}

cmd_upload() {
  local file="$1" name="${2:-$(basename "$1")}"
  if ! has_conf; then
    exit 0
  fi
  : "${RESULTS_FOLDER_ID:?}"
  local remote
  remote="$(detect_remote)"
  rclone copyto "$file" "${remote}:${name}" --drive-root-folder-id "$RESULTS_FOLDER_ID" \
    --retries 5 --low-level-retries 10 >/dev/null 2>&1
}

cmd_lookup() {
  local folder_id="$1" name="$2"
  has_conf || exit 0
  local remote
  remote="$(detect_remote)"
  rclone lsjson "${remote}:" --drive-root-folder-id "$folder_id" --files-only \
    --retries 4 --low-level-retries 8 2>/dev/null | \
    python3 -c 'import json,sys
target=sys.argv[1]
for it in json.loads(sys.stdin.read() or "[]"):
    if it.get("Name")==target and it.get("ID"):
        print(it["ID"]); break' "$name"
}

case "${1:-}" in
  setup)           cmd_setup ;;
  remote)          detect_remote; echo "" ;;
  fetch)           shift; cmd_fetch "$@" ;;
  fetch-in-folder) shift; cmd_fetch_in_folder "$@" ;;
  upload)          shift; cmd_upload "$@" ;;
  lookup)          shift; cmd_lookup "$@" ;;
  *)               exit 2 ;;
esac
