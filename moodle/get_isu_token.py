#!/usr/bin/env python3
"""向義守 Moodle 換一把行動版權杖，存到 ~/.config/moodle-mcp/token（權限 600）。

請你自己在終端機執行：python3 get_isu_token.py
- 帳號、密碼都由你自己輸入；輸入密碼時畫面上不會顯示，也不會存起來或印出來。
- 權杖也不會印在畫面上，只會顯示「成功」或「失敗的原因」。
- 只連 https://moodle.isu.edu.tw，不會連其他網站。
"""
import getpass
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request

BASE = "https://moodle.isu.edu.tw"
DEST_DIR = os.path.expanduser("~/.config/moodle-mcp")
DEST = os.path.join(DEST_DIR, "token")
WANT = [
    "mod_assign_get_assignments",
    "mod_assign_get_submission_status",
    "mod_assign_save_submission",
    "mod_assign_submit_for_grading",
]


def post(path, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, headers={"User-Agent": "MoodleMobile"})
    with urllib.request.urlopen(req, timeout=30, context=ssl.create_default_context()) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def main():
    user = input("學校 Moodle 帳號（學號）：").strip()
    pw = getpass.getpass("密碼（輸入時不會顯示）：")
    if not user or not pw:
        print("帳號或密碼是空的，結束。")
        return 1
    try:
        res = post("/login/token.php", {"username": user, "password": pw, "service": "moodle_mobile_app"})
    except Exception as e:
        print("連線失敗：%s" % type(e).__name__)
        return 1
    finally:
        pw = None
    tok = res.get("token")
    if not tok:
        print("沒有拿到權杖。學校回應：%s %s" % (res.get("errorcode", ""), res.get("error", "")))
        return 1

    os.makedirs(DEST_DIR, mode=0o700, exist_ok=True)
    os.chmod(DEST_DIR, 0o700)
    fd = os.open(DEST, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    os.chmod(DEST, 0o600)
    print("成功：權杖已存到 %s（權限 600，內容不顯示）" % DEST)

    try:
        info = post("/webservice/rest/server.php", {
            "wstoken": tok, "wsfunction": "core_webservice_get_site_info", "moodlewsrestformat": "json"})
        funcs = {f.get("name") for f in info.get("functions", [])}
        print("Moodle 版本：%s" % info.get("release", "?"))
        print("可上傳檔案 uploadfiles=%s，可下載檔案 downloadfiles=%s" % (info.get("uploadfiles"), info.get("downloadfiles")))
        for w in WANT:
            print("  %s %s" % ("有" if w in funcs else "沒有", w))
    except Exception as e:
        print("權杖已存好，但自檢失敗：%s" % type(e).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
