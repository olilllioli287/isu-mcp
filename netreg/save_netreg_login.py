#!/usr/bin/env python3
"""存應用資訊系統（netreg）登入資料給 netreg MCP 用。

由使用者本人在終端機執行：
    python3 save_netreg_login.py

- 帳號用一般輸入，密碼用 getpass（打字不會顯示）。
- 先試登入一次（只試一次，失敗不重試，避免帳號被鎖）。
- 登入成功才寫進 ~/.config/isu-netreg/credentials（權限 600，資料夾 700）。
- 不會把密碼印到畫面或寫到其他地方。
"""
import getpass
import http.cookiejar
import json
import os
import sys
import urllib.parse
import urllib.request

BASE = "https://netreg.isu.edu.tw/Wapp/"
CRED_DIR = os.path.expanduser("~/.config/isu-netreg")
CRED_FILE = os.path.join(CRED_DIR, "credentials")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"


def decode(raw: bytes) -> str:
    for enc in ("utf-8", "big5", "cp950"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def try_login(user: str, pw: str) -> bool:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", UA)]
    opener.open(BASE + "wap_indexmain2.asp", timeout=20).read()
    data = urllib.parse.urlencode({
        "language": "zh_TW",
        "logon_id": user,
        "txtpasswd": pw,
        "submit1": "登入",
    }).encode()
    req = urllib.request.Request(BASE + "Wap_indexmain2.asp", data=data,
                                 headers={"Referer": BASE + "wap_indexmain2.asp"})
    opener.open(req, timeout=20).read()
    with opener.open(BASE + "main.asp", timeout=20) as r:
        final_url = r.geturl().lower()
        body = decode(r.read())
    return "main.asp" in final_url and "登出" in body


def main() -> int:
    print("應用資訊系統登入資料設定（只試登入一次）")
    user = input("帳號（登入頁「帳號」欄填的那個）: ").strip()
    pw = getpass.getpass("密碼（打字不會顯示）: ")
    if not user or not pw:
        print("帳號或密碼是空的，沒有存。")
        return 1
    if len(pw) > 13:
        print("提醒：登入頁的密碼欄最多 13 個字，超過的部分網頁會截掉。")
    try:
        ok = try_login(user, pw)
    except Exception as e:  # 網路錯誤
        print(f"連線失敗，沒有存：{type(e).__name__}")
        return 1
    if not ok:
        print("登入失敗，沒有存。請確認帳號格式和密碼後再跑一次（腳本不會自動重試）。")
        return 1
    os.makedirs(CRED_DIR, mode=0o700, exist_ok=True)
    os.chmod(CRED_DIR, 0o700)
    fd = os.open(CRED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"username": user, "password": pw}, f)
    os.chmod(CRED_FILE, 0o600)
    print(f"登入成功，已存到 {CRED_FILE}（權限 600）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
