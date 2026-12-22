#!/bin/sh
set -eu

TOKEN_FILE="$HOME/.config/moodle-mcp/token"

if [ ! -f "$TOKEN_FILE" ]; then
    echo "[moodle-mcp] 找不到權杖檔案：$TOKEN_FILE" >&2
    exit 1
fi

PERMS="$(stat -c %a "$TOKEN_FILE" 2>/dev/null || stat -f %Lp "$TOKEN_FILE" 2>/dev/null || true)"
if [ "$PERMS" != "600" ]; then
    echo "[moodle-mcp] 權杖檔案權限必須是 600（目前為 ${PERMS:-未知}），拒絕啟動。請執行：chmod 600 \"$TOKEN_FILE\"" >&2
    exit 1
fi

MOODLE_TOKEN="$(tr -d '\r\n' < "$TOKEN_FILE")"
if [ -z "$MOODLE_TOKEN" ]; then
    echo "[moodle-mcp] 權杖檔案為空，拒絕啟動。" >&2
    exit 1
fi

unset MOODLE_MCP_TEST_ALLOW_DIR
export MOODLE_TOKEN
export MOODLE_URL="https://moodle.isu.edu.tw"

exec python3 "$(dirname "$0")/server.py"
