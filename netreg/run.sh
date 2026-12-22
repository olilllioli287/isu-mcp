#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CRED_FILE="${NETREG_CRED_FILE:-$HOME/.config/isu-netreg/credentials}"

if [ ! -f "$CRED_FILE" ]; then
    echo "[netreg-mcp] 找不到帳密檔：${CRED_FILE}，請先執行 save_netreg_login.py" >&2
    exit 1
fi

if stat -f '%Lp' "$CRED_FILE" >/dev/null 2>&1; then
    PERM="$(stat -f '%Lp' "$CRED_FILE")"
else
    PERM="$(stat -c '%a' "$CRED_FILE")"
fi

if [ "$PERM" != "600" ]; then
    echo "[netreg-mcp] 帳密檔權限必須為 600（目前為 ${PERM}），請執行 chmod 600 \"$CRED_FILE\"" >&2
    exit 1
fi

exec python3 "$SCRIPT_DIR/server.py"
