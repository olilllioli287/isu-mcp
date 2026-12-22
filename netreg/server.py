#!/usr/bin/env python3
"""義守大學應用資訊系統（netreg）MCP 伺服器（v1.2）。

單檔、僅使用 Python 標準函式庫。
- 透過 stdio JSON-RPC 2.0 與 MCP 客戶端通訊。
- 只讀工具解析各系統頁面並回傳結構化 JSON。
- 寫入框架實作兩段式確認碼與快照驗證；v1.2 支援教學意見調查問卷與
  一年級學習成效問卷的開啟、準備與送出，其餘寫入動作依規格回傳 not_ready。
"""
import hashlib
import html as html_lib
from html.parser import HTMLParser
import http.client
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER_NAME = "netreg"
SERVER_VERSION = "1.2.0"
PROTOCOL_VERSION = "2024-11-05"

BASE = os.environ.get("NETREG_BASE", "https://netreg.isu.edu.tw/Wapp/")
CRED_FILE = os.environ.get(
    "NETREG_CRED_FILE",
    os.path.expanduser("~/.config/isu-netreg/credentials"),
)
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
)
REQUEST_DELAY = 0.3
REQUEST_TIMEOUT = 25
CONFIRM_TTL_SECONDS = 15 * 60
PAGE_TEXT_LIMIT = 20000

# 允許 netreg_page 讀取的白名單（轉小寫完全比對，不含 query）
PAGE_WHITELIST = frozenset({
    "wap_13/wap_130430.asp",
    "wap_13/wap_130030.asp",
    "wap_11/wap_110010.asp",
    "wap_11/wap_110020.asp",
    "wap_13/wap_130040.asp",
    "wap_13/wap_130050.asp",
    "wap_14/wap_140020.asp",
    "wap_14/wap_140010.asp",
    "wap_30/wap_302100.asp",
    "wap_13/wap_130100.asp",
    "wap_13/wap_130170.asp",
    "bulletin_main.asp",
    "wap_00/wap_000080.asp",
    "wap_00/wap_000600.asp",
    "wap_00/wap_000600a.asp",
    "wap_12/wap_120010.asp",
    "wap_13/wap_130400.asp",
    "wap_13/wap_130410.asp",
    "wap_main.asp",
    # 2026-12-22 逐頁實測可讀；只用 GET 開頁，不送表單
    "wap_00/wap_000011.asp",  # 我的學號
    "wap_00/wap_000040.asp",  # 學籍資料異動查詢
    "wap_00/wap_000120.asp",  # 我要問問題（課業問題與老師回覆）
    "wap_00/wap_000450.asp",  # 我的證照資料
    "wap_00/wap_000710.asp",  # UCAN 施測結果
    "wap_11/wap_110130.asp",  # 獎狀查詢
    "wap_13/wap_130020.asp",  # 授課計畫查詢（條件頁）
    "wap_13/wap_130090.asp",  # 教學意見調查完成率
    "wap_13/wap_130099.asp",  # 服務教育專區
    "wap_13/wap_130130.asp",  # 教師 Office Hour（條件頁）
    "wap_13/wap_130260.asp",  # 學分學程申請狀態
    "wap_13/wap_130270.asp",  # 特色領域修課情況
    "wap_13/wap_130391.asp",  # 服務教育（一）
    "wap_13/wap_130392.asp",  # 服務教育（二）
    "wap_13/wap_130600.asp",  # 教室使用查詢（條件頁）
    "wap_24/wap_240020.asp",  # 學雜費補助方案狀態
    "wap_40/wap_400700.asp",  # 學分預審（條件頁）
})

# 允許 netreg_write_post 送出的寫入目標白名單（轉小寫完全比對，不含 query；）
WRITE_POST_ALLOWLIST = frozenset({
    "wap_13/wap_130100.asp",  # 教學意見調查問卷送出
    "wap_00/wap_000601.asp",  # 一年級學習成效問卷送出
    "wap_13/wap_130170.asp",  # 課程停修申請（寫入框架保留）
})

# 永不允許讀寫的黑名單路徑
PAGE_BLACKLIST_EXACT = frozenset({
    "wap_13/wap_130810.asp",  # 到課線上簽到
    "wap_00/wap_001400.asp",  # 個人基本資料
    "wap_00/wap_001000.asp",  # 新生基本資料
    "wap_00/wap_000900.asp",  # 轉系申請
    "wap_00/wap_000030.asp",  # 學籍異動
    "wap_00/wap_000700.asp",  # EMAIL 設定
})
PAGE_BLACKLIST_PREFIXES = (
    "wap_22/",  # 就學貸款相關
)
PAGE_BLACKLIST_KEYWORDS = (
    "password",
    "passwd",
    "pwd",
)

STUDENT_ID_RE = re.compile(r"(?<!\d)\d{8}[A-Za-z]?(?![A-Za-z0-9])")


def log(msg: str) -> None:
    sys.stderr.write(f"[netreg-mcp] {msg}\n")
    sys.stderr.flush()


class NetregError(Exception):
    def __init__(self, code: str, message: str, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


# ---------------------------------------------------------------- 安全與遮罩

def sanitize_error(
    text: str,
    username: str = "",
    password: str = "",
    cookies=None,
) -> str:
    """移除錯誤訊息中的帳號、密碼（含 URL 編碼形式）、cookie 值與學號樣式。"""
    if not text:
        return ""
    out = str(text)
    secrets_to_mask = []
    if username:
        secrets_to_mask.extend([
            username,
            urllib.parse.quote(username, safe=""),
            urllib.parse.quote(username),
            urllib.parse.quote_plus(username),
        ])
    if password:
        secrets_to_mask.extend([
            password,
            urllib.parse.quote(password, safe=""),
            urllib.parse.quote(password),
            urllib.parse.quote_plus(password),
        ])
    if cookies:
        for c in cookies:
            val = getattr(c, "value", c)
            if isinstance(val, str) and len(val) >= 4:
                secrets_to_mask.append(val)

    # 長字串先遮，避免短字串先切斷長字串
    seen = set()
    ordered = []
    for s in sorted(secrets_to_mask, key=len, reverse=True):
        if s and s not in seen:
            seen.add(s)
            ordered.append(s)
    for s in ordered:
        out = out.replace(s, "[REDACTED]")

    # 常見 ASP / F5 Cookie 樣式
    out = re.sub(
        r"(ASPSESSIONID[A-Za-z0-9]+=)[A-Za-z0-9]+",
        r"\1[REDACTED]",
        out,
        flags=re.I,
    )
    out = re.sub(
        r"(BIGipServer[A-Za-z0-9_]+=)[^\s;,\"']+",
        r"\1[REDACTED]",
        out,
        flags=re.I,
    )
    out = re.sub(
        r"(Cookie\s*:\s*)[^\r\n]+",
        r"\1[REDACTED]",
        out,
        flags=re.I,
    )
    # 學號樣式（8 碼數字＋可選字母）
    out = STUDENT_ID_RE.sub("[REDACTED_ID]", out)
    return out


def get_base() -> str:
    base = os.environ.get("NETREG_BASE") or BASE
    if not base.endswith("/"):
        base += "/"
    return base


def get_cred_file() -> str:
    return os.environ.get("NETREG_CRED_FILE") or CRED_FILE


def load_credentials(cred_file: str = None) -> tuple:
    """讀取帳密檔，讀前檢查存在且權限為 600。"""
    path = cred_file or get_cred_file()
    if not os.path.exists(path):
        raise NetregError(
            "credentials_missing",
            "找不到帳密檔，請使用者先在終端機執行 save_netreg_login.py。",
        )
    st = os.stat(path)
    mode = st.st_mode & 0o777
    if mode != 0o600:
        raise NetregError(
            "credentials_bad_permissions",
            f"帳密檔權限必須為 600（目前為 {mode:03o}），請執行 chmod 600 後再試。",
        )
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as exc:
        raise NetregError("credentials_invalid", f"帳密檔格式錯誤：{type(exc).__name__}")
    user = str(obj.get("username") or "").strip()
    pw = str(obj.get("password") or "")
    if not user or not pw:
        raise NetregError("credentials_invalid", "帳密檔缺少 username 或 password。")
    return user, pw


def validate_page_path(path: str) -> str:
    """驗證 netreg_page 的路徑（白名單、黑名單、防路徑遍歷）。"""
    if not isinstance(path, str) or not path.strip():
        raise NetregError("invalid_path", "path 不可為空。")
    raw = path.strip()
    if (
        raw.startswith("/")
        or "?" in raw
        or "#" in raw
        or ".." in raw
        or "//" in raw
        or ":" in raw
        or "\\" in raw
        or any(ord(ch) < 32 for ch in raw)
    ):
        raise NetregError("invalid_path", "path 包含不允許的字元或格式（禁止絕對路徑、外站網址、query 或路徑遍歷）。")
    norm = raw.lower()
    if norm in PAGE_BLACKLIST_EXACT or any(norm.startswith(p) for p in PAGE_BLACKLIST_PREFIXES):
        raise NetregError("blacklisted_path", f"路徑 {raw} 位於安全黑名單，禁止存取。")
    if any(kw in norm for kw in PAGE_BLACKLIST_KEYWORDS):
        raise NetregError("blacklisted_path", f"路徑 {raw} 涉及敏感項目，禁止存取。")
    if norm not in PAGE_WHITELIST:
        raise NetregError("path_not_allowed", f"路徑 {raw} 不在允許的查詢白名單內。")
    return norm


def is_path_blacklisted(path: str) -> bool:
    norm = (path or "").strip().lower().split("?", 1)[0]
    if norm in PAGE_BLACKLIST_EXACT:
        return True
    if any(norm.startswith(p) for p in PAGE_BLACKLIST_PREFIXES):
        return True
    if any(kw in norm for kw in PAGE_BLACKLIST_KEYWORDS):
        return True
    return False


# ---------------------------------------------------------------- 解碼

def decode_html(raw: bytes, content_type: str = "") -> str:
    """依下列順序解碼 HTML：
    1. HTTP Content-Type 的 charset 優先
    2. 沒有就用第一個 <meta ... charset=...>
    3. 宣告 big5/cp950 → 先 cp950 再 utf-8；否則先 utf-8 再 cp950
    4. 都失敗才 errors='replace'
    """
    declared = ""
    if content_type:
        m = re.search(r"charset\s*=\s*[\"']?([\w-]+)", content_type, re.I)
        if m:
            declared = m.group(1).lower()
    if not declared:
        m = re.search(rb"<meta\b[^>]*charset\s*=\s*[\"']?([\w-]+)", raw[:4000], re.I)
        if m:
            declared = m.group(1).decode("ascii", "ignore").lower()
    if declared in ("big5", "cp950", "big5-hkscs", "ms950"):
        order = ("cp950", "utf-8")
    else:
        order = ("utf-8", "cp950")
    for enc in order:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- HTTP 與三個唯一 POST 函式

class NetregClient:
    """管理單一記憶體內 session、登入防鎖與節流。"""

    def __init__(self, base: str = None, cred_file: str = None):
        self._base_override = base
        self._cred_file_override = cred_file
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", UA)]
        self.logged_in = False
        self.auth_fail_count = 0
        self.auth_locked = False
        self._last_req_ts = 0.0
        self._call_login_count = 0
        self._username = ""
        self._password = ""

    @property
    def base(self) -> str:
        if self._base_override:
            return self._base_override if self._base_override.endswith("/") else self._base_override + "/"
        return get_base()

    @property
    def cred_file(self) -> str:
        return self._cred_file_override or get_cred_file()

    def reset_call_budget(self) -> None:
        self._call_login_count = 0

    def throttle(self) -> None:
        delay = REQUEST_DELAY
        if delay > 0 and self._last_req_ts > 0:
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < delay:
                time.sleep(delay - elapsed)
        self._last_req_ts = time.monotonic()

    def sanitize(self, text: str) -> str:
        return sanitize_error(text, self._username, self._password, list(self.jar))

    def _check_same_host(self, url: str) -> None:
        base_host = urllib.parse.urlparse(self.base).netloc.lower()
        target_host = urllib.parse.urlparse(url).netloc.lower()
        if not target_host or target_host != base_host:
            raise NetregError("invalid_host", "禁止連線至非目標主機。")

    def ensure_logged_in(self) -> None:
        if not self.logged_in:
            if self._call_login_count >= 1:
                raise NetregError("session_expired", "本次請求已嘗試登入但仍未成功。")
            self._call_login_count += 1
            netreg_login(self)

    def get(self, rel_path: str) -> tuple:
        """GET 站內頁面，遇 session 過期（導回 wap_indexmain2）自動重登一次再試。"""
        self.ensure_logged_in()
        url = urllib.parse.urljoin(self.base, rel_path)
        self._check_same_host(url)

        for attempt in range(2):
            self.throttle()
            try:
                with self.opener.open(url, timeout=REQUEST_TIMEOUT) as resp:
                    final_url = resp.geturl()
                    ctype = resp.headers.get("Content-Type", "")
                    raw = resp.read()
            except Exception as exc:
                raise NetregError("network_error", self.sanitize(f"連線失敗：{type(exc).__name__}: {exc}"))

            if "wap_indexmain2" in final_url.lower():
                self.logged_in = False
                if attempt == 0 and self._call_login_count < 1:
                    self._call_login_count += 1
                    netreg_login(self)
                    continue
                raise NetregError("session_expired", "登入工作階段已過期且重試失敗，請稍後再試。")
            self._check_same_host(final_url)
            return final_url, decode_html(raw, ctype)

        raise NetregError("session_expired", "登入工作階段已過期。")


def netreg_login(client: NetregClient) -> bool:
    """唯一允許登入送出帳密的函式，固定只打 Wap_indexmain2.asp。"""
    if client.auth_locked:
        raise NetregError(
            "auth_locked",
            "登入失敗，請使用者重跑 save_netreg_login.py（本行程已停用自動登入以防鎖帳）。",
        )

    user, pw = load_credentials(client.cred_file)
    client._username = user
    client._password = pw

    # 清空舊 cookie 再重新登入
    client.jar.clear()
    login_get_url = urllib.parse.urljoin(client.base, "wap_indexmain2.asp")
    login_post_url = urllib.parse.urljoin(client.base, "Wap_indexmain2.asp")
    main_url = urllib.parse.urljoin(client.base, "main.asp")
    client._check_same_host(login_post_url)

    try:
        client.throttle()
        with client.opener.open(login_get_url, timeout=REQUEST_TIMEOUT) as r:
            r.read()

        encoded = urllib.parse.urlencode({
            "language": "zh_TW",
            "logon_id": user,
            "txtpasswd": pw,
            "submit1": "登入",
        }).encode("utf-8")
        req = urllib.request.Request(
            login_post_url,
            data=encoded,
            headers={"Referer": login_get_url},
        )
        client.throttle()
        with client.opener.open(req, timeout=REQUEST_TIMEOUT) as r:
            r.read()

        client.throttle()
        with client.opener.open(main_url, timeout=REQUEST_TIMEOUT) as r:
            final_url = r.geturl().lower()
            ctype = r.headers.get("Content-Type", "")
            body = decode_html(r.read(), ctype)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        # 網路錯誤或逾時不計入認證失敗次數
        raise NetregError("network_error", client.sanitize(f"登入連線失敗：{type(exc).__name__}: {exc}"))

    if "main.asp" in final_url and "登出" in body:
        client.auth_fail_count = 0
        client.logged_in = True
        return True

    # 伺服器有回應但不是登入成功 → 計入認證失敗
    client.logged_in = False
    client.auth_fail_count += 1
    if client.auth_fail_count >= 2:
        client.auth_locked = True
        raise NetregError(
            "auth_locked",
            "登入失敗，請使用者重跑 save_netreg_login.py（連續失敗 2 次，已停止自動登入）。",
        )
    raise NetregError("login_failed", "登入失敗，請確認帳號或密碼是否正確。")


def netreg_open_form(
    client: NetregClient,
    rel_path: str,
    fields: dict,
    expected_command: str,
    encoding: str = "cp950",
) -> tuple:
    """唯二無需確認碼的開啟表單函式，限定只打 wap_13/wap_130100.asp 且 command 符合列表值。"""
    if rel_path.lower() != "wap_13/wap_130100.asp":
        raise NetregError("forbidden_path", "netreg_open_form 只允許開啟 wap_13/wap_130100.asp。")
    if not expected_command or fields.get("command") != expected_command:
        raise NetregError("invalid_command", "command 欄位與列表值不符。")

    client.ensure_logged_in()
    url = urllib.parse.urljoin(client.base, "wap_13/wap_130100.asp")
    client._check_same_host(url)

    encoded = urllib.parse.urlencode(fields, encoding=encoding, errors="replace").encode("ascii")

    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=encoded,
            headers={
                "Referer": url,
                "Content-Type": f"application/x-www-form-urlencoded; charset={encoding}",
            },
        )
        client.throttle()
        try:
            with client.opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
                final_url = resp.geturl()
                ctype = resp.headers.get("Content-Type", "")
                raw = resp.read()
        except Exception as exc:
            raise NetregError("network_error", client.sanitize(f"開啟表單失敗：{type(exc).__name__}: {exc}"))

        if "wap_indexmain2" in final_url.lower():
            client.logged_in = False
            if attempt == 0 and client._call_login_count < 1:
                client._call_login_count += 1
                netreg_login(client)
                continue
            raise NetregError("session_expired", "登入工作階段已過期，無法開啟問卷表單。")
        return final_url, decode_html(raw, ctype)

    raise NetregError("session_expired", "登入工作階段已過期。")


def netreg_write_post(
    client: NetregClient,
    confirm,
    form_action: str,
    fields: dict,
    encoding: str = "utf-8",
) -> dict:
    """唯一允許執行寫入送出的函式：必須帶已驗證確認碼，絕不重試，偵測 session_expired。"""
    if not isinstance(confirm, ConfirmRecord) or not confirm.verified_for_submit or not confirm.used:
        raise NetregError("confirm_required", "寫入送出必須提供已驗證且已標記使用的確認碼。")
    norm_action = (form_action or "").strip().lower().split("?", 1)[0]
    if not norm_action or is_path_blacklisted(norm_action):
        raise NetregError("blacklisted_path", "目標表單路徑不在允許範圍內。")
    if norm_action not in WRITE_POST_ALLOWLIST:
        raise NetregError("path_not_allowed", f"目標表單路徑 {form_action} 不在寫入允許清單內。")

    url = urllib.parse.urljoin(client.base, form_action)
    client._check_same_host(url)

    encoded = urllib.parse.urlencode(fields, encoding=encoding, errors="replace").encode("ascii")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "Referer": url,
            "Content-Type": f"application/x-www-form-urlencoded; charset={encoding}",
        },
    )
    client.throttle()
    try:
        with client.opener.open(req, timeout=REQUEST_TIMEOUT) as resp:
            final_url = resp.geturl()
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read()
    except Exception as exc:
        raise NetregError(
            "write_network_error",
            client.sanitize(f"送出時發生連線異常（不確定是否已送出，請到網頁核對）：{type(exc).__name__}: {exc}"),
        )

    if "wap_indexmain2" in final_url.lower():
        client.logged_in = False
        return {
            "ok": False,
            "error": "session_expired",
            "verified": False,
            "message": "登入工作階段已過期，不確定是否已送出，請到網頁核對。",
        }

    return {
        "ok": True,
        "final_url": final_url,
        "html": decode_html(raw, ctype),
    }


# ---------------------------------------------------------------- 寫入框架（確認碼與快照）

class ConfirmRecord:
    def __init__(
        self,
        confirm_id: str,
        action: str,
        key_field: str,
        key_value: str,
        snapshot_hash: str,
        form_action: str,
        fields: dict,
        summary: str,
        irreversible: bool,
        created_at: float,
        expires_at: float,
    ):
        self.confirm_id = confirm_id
        self.action = action
        self.key_field = key_field
        self.key_value = key_value
        self.snapshot_hash = snapshot_hash
        self.form_action = form_action
        self.fields = dict(fields)
        self.summary = summary
        self.irreversible = irreversible
        self.created_at = created_at
        self.expires_at = expires_at
        self.used = False
        self.verified_for_submit = False


def compute_snapshot_hash(form_action: str, fields: dict, page_state) -> str:
    payload = {
        "form_action": form_action,
        "fields": fields,
        "page_state": page_state,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ConfirmStore:
    """記憶體內保存的兩段式確認碼儲存庫（15 分鐘、單次使用、綁定動作與快照）。"""

    def __init__(self, ttl_seconds: int = CONFIRM_TTL_SECONDS, clock=None):
        self.ttl_seconds = ttl_seconds
        self._clock = clock or time.monotonic
        self._records = {}

    def create(
        self,
        action: str,
        key_field: str,
        key_value: str,
        snapshot_hash: str,
        form_action: str,
        fields: dict,
        summary: str,
        irreversible: bool,
    ) -> ConfirmRecord:
        now = self._clock()
        cid = secrets.token_urlsafe(24)
        rec = ConfirmRecord(
            confirm_id=cid,
            action=action,
            key_field=key_field,
            key_value=str(key_value),
            snapshot_hash=snapshot_hash,
            form_action=form_action,
            fields=fields,
            summary=summary,
            irreversible=irreversible,
            created_at=now,
            expires_at=now + self.ttl_seconds,
        )
        self._records[cid] = rec
        return rec

    def peek(self, confirm_id: str):
        return self._records.get(confirm_id)

    def precheck(
        self,
        confirm_id: str,
        expected_action: str,
        key_value: str,
    ) -> ConfirmRecord:
        """在重抓快照前先驗證確認碼有效性，避免無效確認碼觸發任何網路請求。"""
        rec = self._records.get(confirm_id)
        if rec is None:
            raise NetregError("confirm_not_found", "找不到此確認碼，請重新執行 prepare。")
        if rec.used:
            raise NetregError("confirm_already_used", "此確認碼已使用或已作廢，不可重複使用。")
        if self._clock() > rec.expires_at:
            rec.used = True
            raise NetregError("confirm_expired", "此確認碼已超過 15 分鐘有效期限，請重新執行 prepare。")
        if rec.action != expected_action:
            rec.used = True
            raise NetregError("confirm_action_mismatch", "確認碼與動作類型不符，已作廢。")
        if str(key_value) != rec.key_value:
            rec.used = True
            raise NetregError(
                "confirm_key_mismatch",
                f"重述的 {rec.key_field} 與準備階段不一致，確認碼已作廢。",
            )
        return rec

    def consume(
        self,
        confirm_id: str,
        expected_action: str,
        key_value: str,
        current_snapshot_hash: str,
    ) -> ConfirmRecord:
        rec = self._records.get(confirm_id)
        if rec is None:
            raise NetregError("confirm_not_found", "找不到此確認碼，請重新執行 prepare。")
        if rec.used:
            raise NetregError("confirm_already_used", "此確認碼已使用或已作廢，不可重複使用。")
        if self._clock() > rec.expires_at:
            rec.used = True
            raise NetregError("confirm_expired", "此確認碼已超過 15 分鐘有效期限，請重新執行 prepare。")
        if rec.action != expected_action:
            rec.used = True
            raise NetregError("confirm_action_mismatch", "確認碼與動作類型不符，已作廢。")
        if str(key_value) != rec.key_value:
            rec.used = True
            raise NetregError(
                "confirm_key_mismatch",
                f"重述的 {rec.key_field} 與準備階段不一致，確認碼已作廢。",
            )
        if current_snapshot_hash != rec.snapshot_hash:
            rec.used = True
            raise NetregError("snapshot_changed", "頁面狀態在準備與送出之間已變更，已中止送出並作廢確認碼。")

        # 先標記已使用，再交給 netreg_write_post
        rec.used = True
        rec.verified_for_submit = True
        return rec


def execute_two_phase_submit(
    client: NetregClient,
    store: ConfirmStore,
    confirm_id: str,
    expected_action: str,
    key_value: str,
    refetch_snapshot_fn,
    verify_result_fn,
    encoding: str = "utf-8",
) -> dict:
    """通用兩段式送出流程：前置檢查確認碼 → 重抓快照 → 驗證並消耗確認碼 → 單次寫入 → 驗證結果。"""
    store.precheck(confirm_id, expected_action, key_value)
    current_snapshot_hash = refetch_snapshot_fn()
    rec = store.consume(confirm_id, expected_action, key_value, current_snapshot_hash)
    res = netreg_write_post(client, rec, rec.form_action, rec.fields, encoding=encoding)
    if not res.get("ok"):
        return res
    verified, reason = verify_result_fn(res["html"])
    if not verified:
        return {
            "ok": False,
            "error": "verification_failed",
            "verified": False,
            "message": f"可能已送出，請到網頁核對。原因：{reason}",
        }
    return {
        "ok": True,
        "verified": True,
        "message": reason,
    }


# ---------------------------------------------------------------- HTML 解析工具

def clean_text(s: str) -> str:
    s = html_lib.unescape(s or "")
    s = s.replace("\xa0", " ").replace("\u3000", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    lines = [ln.strip() for ln in s.split("\n")]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines)


def clean_inline(s: str) -> str:
    return re.sub(r"\s+", " ", clean_text(s)).strip()


class TableExtractor(HTMLParser):
    """容錯 HTML 表格解析器，支援老舊 ASP 漏寫 <tr>/</tr> 的頁面。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self._table_stack = []
        self._skip_depth = 0

    def _current_table(self):
        return self._table_stack[-1] if self._table_stack else None

    def _ensure_row(self, tbl):
        if tbl["current_row"] is None:
            tbl["current_row"] = {"cells": [], "forms": []}

    def _close_cell(self, tbl):
        if tbl["current_cell"] is not None:
            cell = tbl["current_cell"]
            cell["text"] = clean_text("".join(cell["_parts"]))
            cell["inline"] = clean_inline(cell["text"])
            del cell["_parts"]
            tbl["current_row"]["cells"].append(cell)
            tbl["current_cell"] = None

    def _close_row(self, tbl):
        self._close_cell(tbl)
        if tbl["current_row"] is not None:
            row = tbl["current_row"]
            tbl["current_row"] = None
            # 略過全空的列
            has_content = any(
                c["inline"] or c["links"] or c["inputs"] or c["textareas"]
                for c in row["cells"]
            )
            if row["cells"] and has_content:
                tbl["rows"].append(row)

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        adict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t == "table":
            tbl = {
                "id": adict.get("id", ""),
                "class": adict.get("class", ""),
                "caption_parts": [],
                "in_caption": False,
                "rows": [],
                "current_row": None,
                "current_cell": None,
                "current_form": None,
            }
            self._table_stack.append(tbl)
            return

        tbl = self._current_table()
        if tbl is None:
            return

        if t == "caption":
            tbl["in_caption"] = True
        elif t == "tr":
            self._close_row(tbl)
            tbl["current_row"] = {"cells": [], "forms": []}
        elif t in ("td", "th"):
            self._ensure_row(tbl)
            self._close_cell(tbl)
            tbl["current_cell"] = {
                "tag": t,
                "_parts": [],
                "links": [],
                "inputs": [],
                "textareas": [],
                "_in_textarea": False,
                "_ta_parts": [],
                "_in_a": False,
                "_a_href": "",
                "_a_parts": [],
            }
        elif t == "form":
            self._ensure_row(tbl)
            tbl["current_form"] = {
                "name": adict.get("name", ""),
                "action": adict.get("action", ""),
                "method": adict.get("method", ""),
                "inputs": [],
            }
        elif t == "input":
            inp = {
                "type": adict.get("type", "text").lower(),
                "name": adict.get("name", ""),
                "value": adict.get("value", ""),
                "onclick": adict.get("onclick", ""),
            }
            if tbl["current_form"] is not None:
                tbl["current_form"]["inputs"].append(inp)
            if tbl["current_cell"] is not None:
                tbl["current_cell"]["inputs"].append(inp)
        elif t == "br":
            if tbl["current_cell"] is not None:
                if tbl["current_cell"]["_in_textarea"]:
                    tbl["current_cell"]["_ta_parts"].append("\n")
                else:
                    tbl["current_cell"]["_parts"].append("\n")
            elif tbl["in_caption"]:
                tbl["caption_parts"].append("\n")
        elif t in ("div", "p"):
            if tbl["current_cell"] is not None and tbl["current_cell"]["_parts"]:
                tbl["current_cell"]["_parts"].append("\n")
        elif t == "a":
            if tbl["current_cell"] is not None:
                tbl["current_cell"]["_in_a"] = True
                tbl["current_cell"]["_a_href"] = adict.get("href", "")
                tbl["current_cell"]["_a_parts"] = []
        elif t == "textarea":
            if tbl["current_cell"] is not None:
                tbl["current_cell"]["_in_textarea"] = True
                tbl["current_cell"]["_ta_parts"] = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        tbl = self._current_table()
        if tbl is None:
            return

        if t == "caption":
            tbl["in_caption"] = False
        elif t == "a":
            if tbl["current_cell"] is not None and tbl["current_cell"]["_in_a"]:
                cell = tbl["current_cell"]
                cell["links"].append({
                    "href": cell["_a_href"].strip(),
                    "text": clean_inline("".join(cell["_a_parts"])),
                })
                cell["_in_a"] = False
        elif t == "textarea":
            if tbl["current_cell"] is not None and tbl["current_cell"]["_in_textarea"]:
                cell = tbl["current_cell"]
                cell["textareas"].append(clean_text("".join(cell["_ta_parts"])))
                cell["_in_textarea"] = False
        elif t in ("td", "th"):
            self._close_cell(tbl)
        elif t == "form":
            if tbl["current_form"] is not None and tbl["current_row"] is not None:
                tbl["current_row"]["forms"].append(tbl["current_form"])
            tbl["current_form"] = None
        elif t == "tr":
            if tbl["current_form"] is not None and tbl["current_row"] is not None:
                tbl["current_row"]["forms"].append(tbl["current_form"])
                tbl["current_form"] = None
            self._close_row(tbl)
        elif t == "table":
            if tbl["current_form"] is not None and tbl["current_row"] is not None:
                tbl["current_row"]["forms"].append(tbl["current_form"])
                tbl["current_form"] = None
            self._close_row(tbl)
            finished = self._table_stack.pop()
            finished["caption"] = clean_inline("".join(finished["caption_parts"]))
            del finished["caption_parts"]
            del finished["in_caption"]
            del finished["current_row"]
            del finished["current_cell"]
            del finished["current_form"]
            self.tables.append(finished)

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        tbl = self._current_table()
        if tbl is None:
            return
        if tbl["in_caption"]:
            tbl["caption_parts"].append(data)
            return
        cell = tbl["current_cell"]
        if cell is not None:
            if cell["_in_textarea"]:
                cell["_ta_parts"].append(data)
            else:
                cell["_parts"].append(data)
                if cell["_in_a"]:
                    cell["_a_parts"].append(data)


def extract_tables(html_text: str) -> list:
    p = TableExtractor()
    p.feed(html_text)
    p.close()
    return p.tables


class PlainTextExtractor(HTMLParser):
    """提取頁面純文字（去 script/style/註解，壓空白）。"""

    BLOCK_TAGS = {"p", "div", "tr", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "option"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._parts = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in ("script", "style"):
            self._skip += 1
        elif self._skip == 0 and t in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style"):
            if self._skip > 0:
                self._skip -= 1
        elif self._skip == 0 and t in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._skip == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return clean_text("".join(self._parts))


def html_to_text(html_text: str) -> str:
    p = PlainTextExtractor()
    p.feed(html_text)
    p.close()
    return p.get_text()


# ---------------------------------------------------------------- 各頁面解析器

def _ok(data, source: str, **extra) -> dict:
    res = {"ok": True, "data": data, "source": source}
    res.update(extra)
    return res


def _empty(message: str, source: str, **extra) -> dict:
    res = {"ok": True, "data": [], "empty": True, "message": message, "source": source}
    res.update(extra)
    return res


def _layout_changed(source: str, hint: str) -> dict:
    return {"ok": False, "error": "layout_changed", "hint": hint, "source": source}


WEEKDAYS = "一二三四五六日"
CODE_RE = re.compile(r"[A-Za-z0-9]{4,10}")
SYLLABUS_PAGE = "wap_13/wap_130022.asp"
COURSE_SEARCH_PAGE = "wap_13/wap_130021.asp"
OFFICE_HOUR_PAGE = "wap_13/wap_130140_dip.asp"


def _school_term(args: dict) -> tuple:
    """學年學期；沒給就用今天推算（8 月起為新學年、2～7 月為第 2 學期）。"""
    now = time.localtime()
    roc = now.tm_year - 1911
    year, term = (roc, "1") if now.tm_mon >= 8 else (roc - 1, "1" if now.tm_mon == 1 else "2")
    year = str(args.get("year") or year).strip()
    term = str(args.get("term") or term).strip()
    if not re.fullmatch(r"\d{2,3}", year) or term not in ("1", "2", "3", "4"):
        raise NetregError("invalid_args", "year 要是民國學年（例 115），term 要是 1、2、3（暑修）或 4（寒修）。")
    return year, term


def _need_code(value, label: str) -> str:
    code = str(value or "").strip()
    if not CODE_RE.fullmatch(code):
        raise NetregError("invalid_args", f"{label} 只能是 4～10 個英數字。")
    return code.upper()


def parse_syllabus(html_text: str, course_code: str, source: str = SYLLABUS_PAGE) -> dict:
    text = html_to_text(html_text)
    text = text.split("[Course(Syllabus) Inquiry", 1)[0].strip()  # 後半是同內容的英文版
    # 課號不存在時站方仍回空白表格，課號後面直接接「課程描述」、沒有課名
    if course_code not in text or re.search(re.escape(course_code) + r"\s+課程描述", text):
        return _empty(f"查無 {course_code} 的授課計畫。", source)
    start = text.find("學年度第")
    marker = text.find("授課計畫表", text.find("授課計畫表") + 1)
    if start < 0 and marker > 0:
        text = text[marker:]
    return _ok({"course_code": course_code, "text": text[:PAGE_TEXT_LIMIT]}, source)


def parse_course_search(html_text: str, source: str = COURSE_SEARCH_PAGE) -> dict:
    teacher_ids = dict(re.findall(
        r"qcr_code=(\w+)\">\s*\w+\s*</a>(?:(?!</tr>).)*?wap_130140_dip\.asp\?[^\">]*q_emp_no=(\w+)", html_text, re.S))
    courses = []
    for tbl in extract_tables(html_text):
        header = [c["inline"] for c in tbl["rows"][0]["cells"]] if tbl["rows"] else []
        if "課程代號" not in header or "課程名稱" not in header or len(header) < 19:
            continue
        for row in tbl["rows"][1:]:
            c = [x["inline"].strip() for x in row["cells"]]
            if len(c) < 19 or not CODE_RE.fullmatch(c[1]):
                continue
            courses.append({
                "course_code": c[1], "course_name": c[2], "class": c[3],
                "teacher": c[4].replace("......", "").strip(), "teacher_no": teacher_ids.get(c[1], ""),
                "credits": c[5], "required": c[6], "status": c[7], "limit": c[8], "enrolled": c[9],
                "classroom": c[10].replace(" ()", ""),
                "times": {WEEKDAYS[i]: c[11 + i] for i in range(7) if c[11 + i]},
                "note": c[18],
            })
        break
    text = html_to_text(html_text)
    if not courses:
        # 超過最後一頁時站方回空的「共 筆資料」
        if "查無符合條件" in text or re.search(r"共\s*筆資料", text):
            return _empty("查無符合條件的課程。", source)
        return _layout_changed(source, "找不到課程查詢結果表格。")
    # 同一門課可能佔兩筆（分兩個時段），以「門課程」為準
    m = re.search(r"筆資料，\s*(\d+)\s*門課程", text) or re.search(r"共\s*(\d+)\s*筆", text)
    total = int(m.group(1)) if m else len(courses)
    return _ok({"courses": courses, "total": total, "truncated": total > len(courses)}, source)


def parse_office_hours(html_text: str, source: str = OFFICE_HOUR_PAGE) -> dict:
    text = html_to_text(html_text)
    slots = []
    found = False
    for tbl in extract_tables(html_text):
        if not tbl["rows"] or len(tbl["rows"][0]["cells"]) != 8 or tbl["rows"][0]["cells"][0]["inline"] != "節次":
            continue
        found = True
        for row in tbl["rows"][1:]:
            c = [x["inline"].strip() for x in row["cells"]]
            m = re.match(r"(\w)\s+(\d\d:\d\d)\D+(\d\d:\d\d)", c[0]) if len(c) == 8 else None
            for i, cell in enumerate(c[1:] if m else []):
                if cell:
                    slots.append({"day": WEEKDAYS[i], "period": m.group(1), "time": f"{m.group(2)}-{m.group(3)}",
                                  "office_hour": "Office Hour" in cell, "what": cell})
        break
    if not found:
        return _layout_changed(source, "找不到 Office Hour 時段表。")
    m_name = re.search(r"老師[:：]\s*(\S+)", text)
    m_room = re.search(r"研究室[：:]\s*(?!備註)(\S+)", text)
    if not slots and not m_name:
        return _empty("查無這位老師的資料。", source)
    return _ok({"teacher": m_name.group(1) if m_name else "", "room": m_room.group(1) if m_room else "",
                "office_hours": [x for x in slots if x["office_hour"]],
                "classes": [x for x in slots if not x["office_hour"]]}, source)


def _academic_query(cli, name: str, args: dict) -> dict:
    if name == "netreg_syllabus":
        year, term = _school_term(args)
        code = _need_code(args.get("course_code"), "course_code")
        _, body = cli.get(SYLLABUS_PAGE + "?" + urllib.parse.urlencode(
            {"q_setyear": year, "q_setterm": term, "qcr_code": code}))
        return parse_syllabus(body, code)

    if name == "netreg_course_search":
        year, term = _school_term(args)
        q = {k: str(args.get(a) or "").strip()[:n] for k, a, n in (
            ("majr_no", "dept_no", 3), ("cr_name", "course_name", 30), ("cr_code", "course_code", 8),
            ("teach_name", "teacher", 20), ("outline_keyword", "keyword", 60))}
        if not any(q.values()):
            raise NetregError("invalid_args", "至少要給課名、課號、老師、系所代碼或課綱關鍵字其中一個。")
        q.update({"qry_setyear": year, "qry_setterm": term, "grade_beg": "1", "grade_end": "9", "divi_A": "A",
                  "crdnum_beg": "0", "crdnum_end": "20", "totnum_beg": "0", "totnum_end": "9999",
                  "limitnum_beg": "0", "limitnum_end": "9999", "qry_cr_type": "ZZ",
                  "qry_page_cnt": str(max(1, int(args.get("page") or 1)))})
        q.update({f"sql_{i}": "123456789ABCDEZ" for i in range(1, 8)})
        _, body = cli.get(COURSE_SEARCH_PAGE + "?" + urllib.parse.urlencode(q))
        return parse_course_search(body)

    if name == "netreg_office_hours":
        year, term = _school_term(args)
        no = _need_code(args.get("teacher_no"), "teacher_no")
        _, body = cli.get(OFFICE_HOUR_PAGE + "?" + urllib.parse.urlencode(
            {"q_setyear": year, "setterm": term, "q_emp_no": no}))
        return parse_office_hours(body)

    raise NetregError("unknown_tool", name)


def parse_timetable(html_text: str, source: str = "wap_13/wap_130430.asp") -> dict:
    tables = extract_tables(html_text)
    sched_table = None
    for tbl in tables:
        if "schedule-table" in tbl.get("class", "").lower():
            sched_table = tbl
            break
        if tbl["rows"] and len(tbl["rows"][0]["cells"]) >= 8:
            hdr = " ".join(c["inline"] for c in tbl["rows"][0]["cells"])
            if "星期一" in hdr and "星期五" in hdr:
                sched_table = tbl
                break

    if sched_table is None or len(sched_table["rows"]) < 2:
        return _layout_changed(source, "找不到課表表格（schedule-table 或星期一～星期日表頭）。")

    year, term = "", ""
    m = re.search(r"(\d+)\s*學年\s*第?\s*(\d+)\s*學期", sched_table.get("caption", ""))
    if not m:
        m = re.search(r"(\d+)\s*學年\s*第?\s*(\d+)\s*學期", html_to_text(html_text))
    if m:
        year, term = m.group(1), m.group(2)

    headers = [c["inline"] for c in sched_table["rows"][0]["cells"]]
    days = headers[1:8]
    slots = []

    for row in sched_table["rows"][1:]:
        cells = row["cells"]
        if len(cells) < 8:
            continue
        p_lines = [ln for ln in cells[0]["text"].split("\n") if ln and ln != "|"]
        period = p_lines[0] if p_lines else ""
        time_range = "-".join(p_lines[1:3]) if len(p_lines) >= 3 else (" ".join(p_lines[1:]) if len(p_lines) > 1 else "")

        for idx in range(1, 8):
            cell_text = cells[idx]["text"]
            if not cell_text:
                continue
            lines = [ln.strip() for ln in cell_text.split("\n") if ln.strip()]
            if not lines:
                continue
            code = ""
            category = ""
            m_code = re.search(r"【([A-Za-z0-9]+)】", lines[0])
            if m_code:
                code = m_code.group(1)
            m_cat = re.search(r"[（(]([^）)]+)[）)]", lines[0])
            if m_cat:
                category = m_cat.group(1).strip()

            course_name = lines[1] if len(lines) > 1 else ""
            teacher = ""
            classroom = ""
            for ln in lines[2:]:
                if not teacher and ln.startswith("【") and ln.endswith("】"):
                    teacher = ln.strip("【】").strip()
                elif not classroom:
                    classroom = ln
            slots.append({
                "day": days[idx - 1] if idx - 1 < len(days) else f"星期{idx}",
                "period": period,
                "time": time_range,
                "course_code": code,
                "course_name": course_name,
                "category": category,
                "teacher": teacher,
                "classroom": classroom,
            })

    return _ok({"year": year, "term": term, "slots": slots}, source)


def parse_courses_from_table(html_text: str, source: str) -> dict:
    """解析 18 欄選課清單表（可來自 wap_130030 結果頁或 wap_130430 下半部）。"""
    tables = extract_tables(html_text)
    target = None
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "課程代號" in hdr and "課程名稱" in hdr and "學分數" in hdr:
            target = tbl
            break

    if target is None:
        return None

    hdr = [c["inline"] for c in target["rows"][0]["cells"]]
    day_labels = ["一", "二", "三", "四", "五", "六", "日"]
    courses = []
    total_credits = ""
    credits_summary = ""

    for row in target["rows"][1:]:
        cells = row["cells"]
        first_text = cells[0]["inline"] if cells else ""
        if "總修習學分數" in first_text:
            if len(cells) > 1:
                total_credits = cells[1]["inline"]
            if len(cells) > 3:
                credits_summary = cells[3]["inline"]
            continue
        if len(cells) < 8:
            continue

        code = cells[0]["inline"]
        name = cells[1]["inline"]
        dept = cells[2]["inline"]
        credits = cells[3]["inline"]
        hours = cells[4]["inline"]
        required = cells[5]["inline"]
        teacher = cells[6]["inline"]
        classroom = cells[7]["inline"]

        schedule_parts = []
        if len(cells) >= 15:
            for d_i, d_name in enumerate(day_labels):
                val = cells[8 + d_i]["inline"]
                if val:
                    schedule_parts.append(f"週{d_name} {val}")
        schedule_str = " / ".join(schedule_parts)
        time_room = f"{schedule_str} ({classroom})".strip() if classroom else schedule_str

        # 同課程第二位老師（課號與課名欄留空）合併到上一門課
        if not code and not name and courses:
            prev = courses[-1]
            if teacher and teacher not in prev["teachers"]:
                prev["teachers"].append(teacher)
                prev["teacher"] = "、".join(prev["teachers"])
            if time_room and time_room not in prev["time_room"]:
                prev["time_room"] = f"{prev['time_room']}; {time_room}".strip("; ")
            continue

        if not code and not name:
            continue

        courses.append({
            "course_code": code,
            "course_name": name,
            "department": dept,
            "credits": credits,
            "hours": hours,
            "required": required,
            "teacher": teacher,
            "teachers": [teacher] if teacher else [],
            "classroom": classroom,
            "schedule": schedule_str,
            "time_room": time_room,
        })

    return _ok(
        {
            "courses": courses,
            "total_credits": total_credits,
            "credits_summary": credits_summary,
        },
        source,
    )


def parse_my_courses(html_text: str, source: str = "wap_13/wap_130030.asp") -> dict:
    parsed = parse_courses_from_table(html_text, source)
    if parsed is not None:
        return parsed
    # wap_130030.asp 預設 GET 為查詢條件表單
    if "stcorqry_1" in html_text or "請輸入查詢條件" in html_text:
        return {
            "ok": False,
            "error": "query_form_only",
            "hint": "wap_130030.asp 預設回傳查詢條件表單，需由 wap_130430.asp 取得本學期選課清單。",
            "source": source,
        }
    return _layout_changed(source, "找不到選課清單表格或查詢條件表單。")


def parse_scores(html_text: str, term: str, source: str) -> dict:
    text = html_to_text(html_text)
    tables = extract_tables(html_text)

    # 歷年成績上方的畢業學分表（若有）
    grad_credits = {}
    score_tables = []
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        hdr_join = " ".join(hdr)
        if "畢業總學分" in hdr_join and len(tbl["rows"]) >= 2:
            vals = [c["inline"] for c in tbl["rows"][1]["cells"]]
            grad_credits = {hdr[i]: vals[i] for i in range(min(len(hdr), len(vals)))}
        elif any(k in hdr_join for k in ("課程名稱", "科目名稱", "學期成績", "成績")):
            score_tables.append(tbl)

    # 檢查尚未開放
    m_not_open = re.search(r"([^\n]*(?:尚未開放|未開放|非查詢期間|非開放期間)[^\n]*)", text)
    if m_not_open and not score_tables:
        return {
            "ok": False,
            "error": "not_open",
            "message": m_not_open.group(1).strip(),
            "source": source,
        }

    # 檢查無資料
    m_empty = re.search(r"([^\n]*(?:找不到資料|查無歷年成績資料|查無成績資料|查無資料)[^\n]*)", text)
    if m_empty and not score_tables:
        extra = {}
        if grad_credits:
            extra["graduation_credits"] = grad_credits
        return _empty(m_empty.group(1).strip(), source, **extra)

    if not score_tables:
        return _layout_changed(source, f"找不到成績表格，亦無「找不到資料／尚未開放」訊息（term={term}）。")

    records = []
    for tbl in score_tables:
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        for row in tbl["rows"][1:]:
            vals = [c["inline"] for c in row["cells"]]
            item = {hdr[i] if i < len(hdr) else f"col_{i}": vals[i] for i in range(len(vals))}
            records.append(item)

    data = {"term": term, "scores": records}
    if grad_credits:
        data["graduation_credits"] = grad_credits
    return _ok(data, source)


def parse_absence(html_text: str, source: str = "wap_13/wap_130040.asp") -> dict:
    text = html_to_text(html_text)
    tables = extract_tables(html_text)

    if "曠課率" not in text and "缺課率" not in text and "請假曠課" not in text:
        return _layout_changed(source, "找不到請假曠課統計區塊。")

    summary = {}
    m_term = re.search(r"(\d+/\d+)\s*\(([^)]+)\)", text)
    if m_term:
        summary["term"] = m_term.group(1)
        summary["week"] = m_term.group(2)

    m_weekly = re.search(r"每週課程共\(小時\)\s*:\s*([^\n]+)", text)
    if m_weekly:
        summary["weekly_hours"] = m_weekly.group(1).strip()

    m_pie1 = re.search(r'id="pie1"[^>]*>.*?曠課率.*?(\d+(?:\.\d+)?%)', html_text, re.S)
    if m_pie1:
        summary["truancy_rate"] = m_pie1.group(1)
    m_pie2 = re.search(r'id="pie2"[^>]*>.*?缺課率.*?(\d+(?:\.\d+)?%)', html_text, re.S)
    if m_pie2:
        summary["absence_rate"] = m_pie2.group(1)

    # 五種假別總時數卡片
    totals = {}
    for label in ("曠課", "事假", "病假", "公假", "其他"):
        m_cat = re.search(
            rf"class=\"col-auto alert[^\"]*\"\s*>\s*{label}\s*.*?<BR>\s*(?:<a[^>]*>)?\s*(\d+)",
            html_text,
            re.I | re.S,
        )
        if m_cat:
            totals[label] = int(m_cat.group(1))
    summary["totals_by_type"] = totals

    # 解析頁面中的各科缺曠統計表
    course_stats = []
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "課程名稱" in hdr and "曠課時數" in hdr:
            for row in tbl["rows"][1:]:
                cells = row["cells"]
                if len(cells) < 7:
                    continue
                name_lines = [ln for ln in cells[2]["text"].split("\n") if ln]
                course_stats.append({
                    "required": cells[1]["inline"],
                    "course_name": name_lines[0] if name_lines else "",
                    "course_code": name_lines[1] if len(name_lines) > 1 else "",
                    "hours": cells[3]["inline"],
                    "absent_hours": cells[4]["inline"],
                    "truancy_rate": cells[5]["inline"],
                    "absence_rate": cells[6]["inline"],
                })
            break

    # 解析 JS append 進去的假別明細（#TBODY_absent_hours 等）
    details = []
    for m_app in re.finditer(r'\$\("#TBODY_(\w+)"\)\.append\(`(.*?)`\)', html_text, re.S):
        cat_key = m_app.group(1)
        frag = f"<table>{m_app.group(2)}</table>"
        frag_tables = extract_tables(frag)
        if not frag_tables:
            continue
        for row in frag_tables[0]["rows"]:
            cells = row["cells"]
            if len(cells) < 5:
                continue
            name_lines = [ln for ln in cells[1]["text"].split("\n") if ln]
            details.append({
                "category": cat_key,
                "required": cells[0]["inline"],
                "course_name": name_lines[0] if name_lines else "",
                "course_code": name_lines[1] if len(name_lines) > 1 else "",
                "weekly_hours": cells[2]["inline"],
                "hours": cells[3]["inline"],
                "rate": cells[4]["inline"],
            })

    if not summary.get("truancy_rate") and not course_stats and not totals:
        return _layout_changed(source, "無法從請假曠課頁面解析出統計或明細。")

    return _ok(
        {
            "summary": summary,
            "course_stats": course_stats,
            "details": details,
        },
        source,
    )


def parse_warnings(html_text: str, source: str = "wap_13/wap_130050.asp") -> dict:
    text = html_to_text(html_text)
    tables = extract_tables(html_text)

    year, term = "", ""
    m = re.search(r"(\d+)\s*學年\s*第?\s*(\d+)\s*學期", text)
    if m:
        year, term = m.group(1), m.group(2)

    target = None
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "課程代號" in hdr and "課程名稱" in hdr and "預警原因" in hdr:
            target = tbl
            break

    if target is None:
        m_empty = re.search(r"([^\n]*(?:無預警|查無資料|找不到資料)[^\n]*)", text)
        if m_empty:
            return _empty(m_empty.group(1).strip(), source)
        return _layout_changed(source, "找不到期中預警名單表格。")

    warnings = []
    for row in target["rows"][1:]:
        cells = row["cells"]
        if len(cells) < 5:
            continue
        warnings.append({
            "department": cells[0]["inline"],
            "course_code": cells[1]["inline"],
            "course_name": cells[2]["inline"],
            "credits": cells[3]["inline"],
            "reason": cells[4]["inline"],
            "note": cells[5]["inline"] if len(cells) > 5 else "",
        })

    if not warnings:
        return _empty("無期中預警課程", source, year=year, term=term)
    return _ok({"year": year, "term": term, "warnings": warnings}, source)


def parse_fee(html_text: str, source: str = "wap_14/wap_140020.asp") -> dict:
    tables = extract_tables(html_text)
    fee_table = None
    receipt_table = None

    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "繳款項目" in hdr and "繳款金額" in hdr:
            if "繳費情形" in hdr and fee_table is None:
                fee_table = tbl
            elif "查詢" in hdr and receipt_table is None:
                receipt_table = tbl

    if fee_table is None:
        text = html_to_text(html_text)
        m_empty = re.search(r"([^\n]*(?:查無|找不到資料|無繳費)[^\n]*)", text)
        if m_empty:
            return _empty(m_empty.group(1).strip(), source)
        return _layout_changed(source, "找不到繳費單表格。")

    bills = []
    for row in fee_table["rows"][1:]:
        cells = row["cells"]
        if len(cells) < 6:
            continue
        links = []
        for c in cells:
            for lk in c["links"]:
                if lk["href"]:
                    links.append(lk["href"])
        bills.append({
            "year": cells[0]["inline"],
            "term": cells[1]["inline"],
            "item": cells[2]["inline"],
            "amount": cells[3]["inline"],
            "method": cells[4]["inline"],
            "status": cells[5]["inline"],
            "links": links,
        })

    # 繳費證明單下載表單連結（不自動下載）
    pdf_action = ""
    m_pdf = re.search(r'<form[^>]*name\s*=\s*["\']?PDFprint["\']?[^>]*action\s*=\s*["\']([^"\']+)["\']', html_text, re.I)
    if m_pdf:
        pdf_action = m_pdf.group(1).strip()

    receipts = []
    if receipt_table is not None:
        for row in receipt_table["rows"][1:]:
            cells = row["cells"]
            if len(cells) < 4:
                continue
            receipts.append({
                "year": cells[0]["inline"],
                "term": cells[1]["inline"],
                "item": cells[2]["inline"],
                "amount": cells[3]["inline"],
                "download_form_url": pdf_action,
            })

    return _ok({"bills": bills, "receipts": receipts, "pdf_form_url": pdf_action}, source)


def parse_register_status(html_text: str, source: str = "wap_14/wap_140010.asp") -> dict:
    text = html_to_text(html_text)
    tables = extract_tables(html_text)

    year, term = "", ""
    m_yt = re.search(r"(\d+)\s*學年度?\s*第?\s*(\d+)\s*學期", text)
    if m_yt:
        year, term = m_yt.group(1), m_yt.group(2)

    status_text = ""
    m_alert = re.search(r'<div[^>]*class="[^"]*alert[^"]*"[^>]*>(.*?)</div>\s*(?:<HR|<hr)', html_text, re.S)
    if m_alert:
        status_text = clean_inline(html_to_text(m_alert.group(1)))
    else:
        m_reg = re.search(r"([^\n]*(?:註冊作業|尚未註冊|未完成註冊|已完成[^\n]*註冊)[^\n]*)", text)
        if m_reg:
            status_text = m_reg.group(1).strip()

    payments = []
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "繳款項目" in hdr and "繳費情形" in hdr:
            for row in tbl["rows"][1:]:
                cells = row["cells"]
                if len(cells) < 6:
                    continue
                payments.append({
                    "year": cells[0]["inline"],
                    "term": cells[1]["inline"],
                    "item": cells[2]["inline"],
                    "amount": cells[3]["inline"],
                    "method": cells[4]["inline"],
                    "status": cells[5]["inline"],
                })
            break

    if not status_text and not payments:
        return _layout_changed(source, "找不到註冊狀態橫幅或繳款明細表。")

    registered = ("已完成" in status_text and "註冊" in status_text) and ("未完成" not in status_text)
    return _ok(
        {
            "year": year,
            "term": term,
            "registered": registered,
            "status_text": status_text,
            "payments": payments,
        },
        source,
    )


def _strip_masked_nbsp(s: str) -> str:
    return re.sub(r"&xxxx;", " ", s).strip()


def parse_leave_list(html_text: str, source: str = "wap_30/wap_302100.asp") -> dict:
    tables = extract_tables(html_text)
    target = None
    max_hours = None
    used_hours = None
    year, term = "", ""

    for tbl in tables:
        if not tbl["rows"]:
            continue
        first_row_text = " ".join(c["inline"] for c in tbl["rows"][0]["cells"])
        if "請假時數上限" in first_row_text or "新增假單申請" in first_row_text:
            target = tbl
            m_yt = re.search(r"(\d+)\s*學年度?\s*第?\s*(\d+)\s*學期", first_row_text)
            if m_yt:
                year, term = m_yt.group(1), m_yt.group(2)
            m_hrs = re.search(r"請假時數上限為\s*(\d+)\s*[，,]\s*目前請假累計時數\s*(\d+)", first_row_text)
            if m_hrs:
                max_hours = int(m_hrs.group(1))
                used_hours = int(m_hrs.group(2))
            break

    if target is None:
        return _layout_changed(source, "找不到學生假單申請表格與請假時數上限。")

    # 第 0 列為標題與時數、第 1 列為欄位名（遮罩頁會是「測測測測」）、第 2 列起為假單資料
    leaves = []
    for row in target["rows"][2:]:
        cells = row["cells"]
        if len(cells) < 5:
            continue
        action_label = ""
        actions = []
        if len(cells) >= 6:
            actions = [inp["value"].strip() for inp in cells[5]["inputs"]
                       if inp["type"] in ("submit", "button") and inp["value"]]
            action_label = actions[0] if actions else ""
            if not action_label:
                action_label = _strip_masked_nbsp(cells[5]["inline"])
        leaves.append({
            "leave_type": _strip_masked_nbsp(cells[0]["inline"]),
            "leave_no": _strip_masked_nbsp(cells[1]["inline"]),
            "apply_date": _strip_masked_nbsp(cells[2]["inline"]),
            "reason": _strip_masked_nbsp(cells[3]["inline"]),
            "leave_date": _strip_masked_nbsp(cells[4]["inline"]),
            "action_label": action_label,
            "actions": actions,
            "returned": any("退回" in a for a in actions),  # 被簽核關卡退回，要補件或重送
        })

    return _ok(
        {
            "year": year,
            "term": term,
            "max_hours": max_hours,
            "used_hours": used_hours,
            "leaves": leaves,
        },
        source,
    )


def parse_surveys(html_text: str, source: str = "wap_13/wap_130100.asp") -> dict:
    tables = extract_tables(html_text)
    target = None
    header_idx = -1

    for tbl in tables:
        for idx, row in enumerate(tbl["rows"]):
            hdr = [c["inline"] for c in row["cells"]]
            if "課程代號" in hdr and "課程名稱" in hdr and "開課教師" in hdr:
                target = tbl
                header_idx = idx
                break
        if target is not None:
            break

    if target is None:
        text = html_to_text(html_text)
        m_empty = re.search(r"([^\n]*(?:非[^\n]*填寫期間|目前無[^\n]*問卷|查無資料|找不到資料)[^\n]*)", text)
        if m_empty:
            return _empty(m_empty.group(1).strip(), source)
        return _layout_changed(source, "找不到教學意見調查問卷列表表格。")

    surveys = []
    for row in target["rows"][header_idx + 1:]:
        cells = row["cells"]
        if len(cells) < 5:
            continue
        # 收集該列所有 form input（包含 submit1 與 hidden 欄位）
        form_fields = {}
        for fm in row.get("forms", []):
            for inp in fm["inputs"]:
                if inp["name"]:
                    form_fields[inp["name"]] = inp["value"]
        for c in cells:
            for inp in c["inputs"]:
                if inp["name"] and inp["name"] not in form_fields:
                    form_fields[inp["name"]] = inp["value"]

        course_code = form_fields.get("crcode") or cells[1]["inline"]
        teachcode = form_fields.get("teachcode", "")
        course_name = cells[2]["inline"]
        teacher = cells[3]["inline"]
        status = cells[4]["inline"]
        submit_val = form_fields.get("submit1", "")
        cmd_val = form_fields.get("command", "")

        # 已填寫為「日期時間＋填寫」且按鈕「修改問卷」；未填為「未填寫」且按鈕「填寫問卷」
        done = (
            ("填寫" in status and "未填寫" not in status)
            or submit_val == "修改問卷"
            or cmd_val == "Redo_SURVEY"
        )
        survey_key = f"{course_code}|{teachcode}" if teachcode else course_code

        surveys.append({
            "survey_key": survey_key,
            "course_code": course_code,
            "teachcode": teachcode,
            "course_name": course_name,
            "teacher": teacher,
            "status": status,
            "done": done,
            "button_label": submit_val,
            "form_fields": form_fields,
        })

    remaining = None
    m_rem = re.search(r"尚有\s*(\d+)\s*份", html_to_text(html_text))
    if m_rem:
        remaining = int(m_rem.group(1))

    return _ok({"surveys": surveys, "remaining_count": remaining}, source)


def parse_course_stop_list(html_text: str, source: str = "wap_13/wap_130170.asp") -> dict:
    text = html_to_text(html_text)
    tables = extract_tables(html_text)

    target = None
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "課程代號" in hdr and "課程名稱" in hdr and "停修" in hdr:
            target = tbl
            break

    m_period = re.search(r"([^\n]*課程停修申請期間[^\n]*)", text)
    period_message = m_period.group(1).strip() if m_period else ""
    if target is None and not period_message:
        return _layout_changed(source, "找不到課程停修申請期間訊息與課程表格。")

    in_period = True
    if period_message and ("非" in period_message or "未開放" in period_message):
        in_period = False

    courses = []
    if target is not None:
        for row in target["rows"][1:]:
            cells = row["cells"]
            if len(cells) < 5:
                continue
            code = cells[1]["inline"]
            name = cells[2]["inline"]
            if not code and not name:
                continue
            courses.append({
                "department": cells[0]["inline"],
                "course_code": code,
                "course_name": name,
                "credits": cells[3]["inline"],
                "required": cells[4]["inline"],
                "stop_status": cells[5]["inline"] if len(cells) > 5 else "",
            })

    return _ok(
        {
            "in_period": in_period,
            "period_message": period_message,
            "courses": courses,
        },
        source,
    )


def parse_bulletin(html_text: str, source: str = "bulletin_main.asp?bulletin_type=cc") -> dict:
    tables = extract_tables(html_text)
    target = None
    for tbl in tables:
        if not tbl["rows"]:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "公告日期" in hdr and "公告單位" in hdr:
            target = tbl
            break

    if target is None:
        return _layout_changed(source, "找不到應用資訊系統公告表格。")

    items = []
    for row in target["rows"][1:]:
        cells = row["cells"]
        if len(cells) < 3:
            continue
        title = cells[0]["inline"]
        content = "\n".join(cells[0]["textareas"]).strip()
        link = cells[0]["links"][0]["href"] if cells[0]["links"] else None
        date_str = cells[1]["inline"]
        unit = cells[2]["inline"]
        items.append({
            "title": title,
            "content": content,
            "date": date_str,
            "unit": unit,
            "link": link,
        })

    if not items:
        return _empty("目前沒有公告", source)
    return _ok({"bulletins": items}, source)


def parse_tutor(html_text: str, source: str = "wap_00/wap_000080.asp") -> dict:
    text = html_to_text(html_text)
    if "導師：" not in text and "導師:" not in text:
        return _layout_changed(source, "找不到導師資訊區塊。")

    year, term = "", ""
    m_yt = re.search(r"(\d+)\s*學年\s*第?\s*(\d+)\s*學期", text)
    if m_yt:
        year, term = m_yt.group(1), m_yt.group(2)

    tutor_name, department = "", ""
    m_tutor = re.search(r"導師[：:]\s*([^\n]+)", text)
    if m_tutor:
        raw_t = m_tutor.group(1).strip()
        m_td = re.match(r"([^（(]+)[（(]([^）)]+)[）)]", raw_t)
        if m_td:
            tutor_name = m_td.group(1).strip()
            department = m_td.group(2).strip()
        else:
            tutor_name = raw_t

    advisor = ""
    m_adv = re.search(r"系教官[：:]\s*([^\n]+)", text)
    if m_adv:
        advisor = m_adv.group(1).strip()

    office = ""
    m_off = re.search(r"研究室[：:]\s*([A-Za-z0-9\-]+)", text)
    if m_off:
        office = m_off.group(1).strip()

    email = ""
    m_em = re.search(r"E-?Mail\s*[：:]\s*([\w.+-]+@[\w-]+(?:\.[\w-]+)+)", text, re.I)
    if m_em:
        email = m_em.group(1).strip()

    career_tutor = ""
    m_ct = re.search(r"職涯輔導教師\s+([^\n]+)", text)
    if m_ct:
        career_tutor = m_ct.group(1).strip()

    # 從導師課表提取 Office Hour 時段
    office_hours = []
    tables = extract_tables(html_text)
    for tbl in tables:
        if not tbl["rows"] or len(tbl["rows"][0]["cells"]) < 8:
            continue
        hdr = [c["inline"] for c in tbl["rows"][0]["cells"]]
        if "星期一" not in " ".join(hdr):
            continue
        days = hdr[1:8]
        for row in tbl["rows"][1:]:
            cells = row["cells"]
            if len(cells) < 8:
                continue
            p_lines = [ln for ln in cells[0]["text"].split("\n") if ln and ln != "|"]
            period = p_lines[0] if p_lines else ""
            time_range = "-".join(p_lines[1:3]) if len(p_lines) >= 3 else ""
            for idx in range(1, 8):
                if "office hour" in cells[idx]["inline"].lower():
                    office_hours.append({
                        "day": days[idx - 1],
                        "period": period,
                        "time": time_range,
                    })
        break

    return _ok(
        {
            "year": year,
            "term": term,
            "tutor_name": tutor_name,
            "department": department,
            "office": office,
            "email": email,
            "advisor": advisor,
            "career_tutor": career_tutor,
            "office_hours": office_hours,
        },
        source,
    )


def _split_inline_label_and_trailing(raw_str: str) -> tuple:
    """將緊接在 radio/checkbox 後的顯示文字拆成 (選項文字, 留給後續輸入框的前置文字)。"""
    if not raw_str:
        return "", ""
    s = html_lib.unescape(raw_str)
    s = s.replace("\xa0", " ").replace("\u3000", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in s.split("\n")]
    non_empty = [ln for ln in lines if ln]
    if not non_empty:
        return "", ""
    label = non_empty[0]
    trailing = " ".join(non_empty[1:]).strip() if len(non_empty) > 1 else ""
    return label, trailing


def _group_survey_fields(raw_fields: list, default_radio_required: bool = False) -> tuple:
    """將表單原始欄位聚合成結構化題目清單與文字欄位預設值表。"""
    grouped = {}
    order = []
    multi_by_group = {}
    text_defaults = {}

    for f in raw_fields:
        ftype = f["type"]
        name = f["name"]
        if ftype == "radio":
            if name not in grouped:
                grouped[name] = {
                    "name": name,
                    "type": "radio",
                    "section": f.get("section", ""),
                    "question": f.get("question", ""),
                    "options": [],
                    "required": bool(f.get("required")) or default_radio_required,
                }
                order.append(name)
            else:
                if f.get("required"):
                    grouped[name]["required"] = True
            grouped[name]["options"].append({
                "value": f.get("value", ""),
                "label": f.get("label", ""),
            })
        elif ftype == "checkbox":
            div_id = f.get("div_id", "")
            if div_id:
                group_id = div_id
            else:
                stripped = re.sub(r"M\d+(?:/.*)?$", "", name)
                group_id = stripped if stripped and stripped != name else name
            gkey = f"multi:{group_id}"
            if gkey not in grouped:
                entry = {
                    "group": group_id,
                    "type": "multi",
                    "section": f.get("section", ""),
                    "question": f.get("question", ""),
                    "options": [],
                    "other_text": None,
                    "required": bool(f.get("required")),
                }
                grouped[gkey] = entry
                multi_by_group[group_id] = entry
                order.append(gkey)
            else:
                if f.get("required"):
                    grouped[gkey]["required"] = True
            grouped[gkey]["options"].append({
                "name": name,
                "value": f.get("value", "") or "Y",
                "label": f.get("label", ""),
            })
        elif ftype == "text":
            text_defaults[name] = f.get("value", "")
            div_id = f.get("div_id", "")
            matched_multi = None
            if div_id and div_id in multi_by_group:
                matched_multi = multi_by_group[div_id]
            else:
                for gid, mentry in multi_by_group.items():
                    if name.startswith(f"{gid}T"):
                        matched_multi = mentry
                        break
            if matched_multi is not None and not matched_multi.get("other_text"):
                matched_multi["other_text"] = name
                continue

            q_text = f.get("question", "")
            prefix = f.get("inline_prefix", "")
            if prefix:
                if q_text and prefix not in q_text:
                    q_text = f"{q_text}（{prefix}）"
                elif not q_text:
                    q_text = prefix
            key = f"text:{name}#{len(order)}"
            grouped[key] = {
                "name": name,
                "type": "text",
                "section": f.get("section", ""),
                "question": q_text,
                "required": bool(f.get("required")),
            }
            order.append(key)
        elif ftype == "textarea":
            text_defaults[name] = f.get("value", "")
            key = f"textarea:{name}#{len(order)}"
            grouped[key] = {
                "name": name,
                "type": "textarea",
                "section": f.get("section", ""),
                "question": f.get("question", ""),
                "required": bool(f.get("required")),
            }
            order.append(key)
        elif ftype == "select":
            key = f"select:{name}#{len(order)}"
            grouped[key] = {
                "name": name,
                "type": "select",
                "section": f.get("section", ""),
                "question": f.get("question", ""),
                "options": list(f.get("options", [])),
                "required": bool(f.get("required")),
            }
            order.append(key)

    questions = [grouped[k] for k in order]
    return questions, text_defaults


class SurveyFormParser(HTMLParser):
    """解析打開後的教學意見問卷表單（含選項文字、checkbox 群組、hidden 與 submit）。"""

    _IGNORED_SECTIONS = frozenset({"題號", "問題", "題號 問題"})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._in_form = False
        self._has_form = False
        self.form_action = ""
        self.hidden_fields = {}
        self.submit_button = None
        self.fields = []

        self._current_section = ""
        self._in_tr = False
        self._in_strong = False
        self._row_strong_parts = []
        self._row_has_input = False

        self._current_div_id = ""
        self._question_parts = []
        self._seen_input = False
        self._pending_label_field = None
        self._pending_label_parts = []
        self._trailing_prefix = ""

        self._in_select = None
        self._in_option = False
        self._opt_val = ""
        self._opt_parts = []

        self._in_textarea = None
        self._ta_parts = []

    def _flush_pending_label(self) -> None:
        if self._pending_label_field is not None:
            raw = "".join(self._pending_label_parts)
            label, trailing = _split_inline_label_and_trailing(raw)
            self._pending_label_field["label"] = label
            self._trailing_prefix = trailing
            self._pending_label_field = None
            self._pending_label_parts = []

    def _finalize_row(self) -> None:
        self._flush_pending_label()
        if self._in_tr and not self._row_has_input:
            sec = clean_inline(" ".join(self._row_strong_parts))
            if (
                sec
                and sec not in self._IGNORED_SECTIONS
                and "學年" not in sec
                and "學期" not in sec
            ):
                self._current_section = sec
        self._in_tr = False
        self._in_strong = False
        self._row_strong_parts = []
        self._row_has_input = False
        self._current_div_id = ""
        self._question_parts = []
        self._seen_input = False
        self._trailing_prefix = ""

    def _accept_field(self) -> bool:
        return self._in_form or not self._has_form

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        adict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t in ("script", "style"):
            self._skip += 1
            return
        if self._skip > 0:
            return

        if t == "form":
            self._finalize_row()
            if not self._has_form:
                self._has_form = True
                self._in_form = True
                self.form_action = adict.get("action", "").strip()
            return

        if t == "tr":
            self._finalize_row()
            self._in_tr = True
            return

        if t == "div":
            self._flush_pending_label()
            div_id = adict.get("id", "").strip()
            if div_id and self._accept_field():
                self._current_div_id = div_id
                self._question_parts = []
                self._seen_input = False
                self._trailing_prefix = ""
            return

        if t in ("strong", "b"):
            if self._in_tr and not self._row_has_input:
                self._in_strong = True
            return

        if t == "br":
            self._flush_pending_label()
            if not self._seen_input and self._question_parts:
                self._question_parts.append(" ")
            return

        if t in ("p", "td", "th"):
            self._flush_pending_label()
            if t == "td" and self._in_strong:
                self._in_strong = False
            return

        if t == "input":
            self._flush_pending_label()
            itype = adict.get("type", "text").lower().strip()
            name = adict.get("name", "").strip()
            val = adict.get("value", "")

            if itype == "hidden":
                if self._in_form and name:
                    self.hidden_fields[name] = val
                return
            if itype == "submit":
                if self._in_form and self.submit_button is None and (name or val):
                    self.submit_button = {"name": name, "value": val}
                return
            if itype in ("button", "reset", "image"):
                return
            if not name or not self._accept_field():
                return

            # 老舊 ASP 頁面會寫 type="input"，視同文字輸入框
            norm_type = "text" if itype not in ("radio", "checkbox") else itype
            self._row_has_input = True
            self._seen_input = True
            q_text = clean_inline("".join(self._question_parts))
            field = {
                "name": name,
                "type": norm_type,
                "value": val,
                "label": "",
                "question": q_text,
                "section": self._current_section,
                "div_id": self._current_div_id,
                "inline_prefix": self._trailing_prefix if norm_type == "text" else "",
                "required": "required" in adict,
            }
            self._trailing_prefix = ""
            self.fields.append(field)
            if norm_type in ("radio", "checkbox"):
                self._pending_label_field = field
                self._pending_label_parts = []
            return

        if t == "textarea":
            self._flush_pending_label()
            name = adict.get("name", "").strip()
            if name and self._accept_field():
                self._row_has_input = True
                self._seen_input = True
                self._in_textarea = {
                    "name": name,
                    "type": "textarea",
                    "value": "",
                    "question": clean_inline("".join(self._question_parts)),
                    "section": self._current_section,
                    "div_id": self._current_div_id,
                    "required": "required" in adict,
                }
                self._ta_parts = []
                self._trailing_prefix = ""
            return

        if t == "select":
            self._flush_pending_label()
            name = adict.get("name", "").strip()
            if name and self._accept_field():
                self._row_has_input = True
                self._seen_input = True
                self._in_select = {
                    "name": name,
                    "type": "select",
                    "options": [],
                    "question": clean_inline("".join(self._question_parts)),
                    "section": self._current_section,
                    "div_id": self._current_div_id,
                    "required": "required" in adict,
                }
                self._trailing_prefix = ""
            return

        if t == "option" and self._in_select is not None:
            self._in_option = True
            self._opt_val = adict.get("value", "")
            self._opt_parts = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style"):
            if self._skip > 0:
                self._skip -= 1
            return
        if self._skip > 0:
            return

        if t == "form":
            self._finalize_row()
            self._in_form = False
            return
        if t == "option" and self._in_select is not None and self._in_option:
            self._in_select["options"].append({
                "value": self._opt_val,
                "label": clean_inline("".join(self._opt_parts)),
            })
            self._in_option = False
            return
        if t == "select" and self._in_select is not None:
            self.fields.append(self._in_select)
            self._in_select = None
            return
        if t == "textarea" and self._in_textarea is not None:
            self._in_textarea["value"] = "".join(self._ta_parts)
            self.fields.append(self._in_textarea)
            self._in_textarea = None
            self._ta_parts = []
            return
        if t in ("strong", "b"):
            self._in_strong = False
            return
        if t == "div":
            self._flush_pending_label()
            self._current_div_id = ""
            return
        if t in ("td", "th", "p"):
            self._flush_pending_label()
            return
        if t == "tr":
            self._finalize_row()

    def handle_data(self, data):
        if self._skip > 0:
            return
        if self._in_option:
            self._opt_parts.append(data)
            return
        if self._in_textarea is not None:
            self._ta_parts.append(data)
            return
        if self._pending_label_field is not None:
            self._pending_label_parts.append(data)
            return
        if self._in_tr:
            if self._in_strong and not self._row_has_input:
                self._row_strong_parts.append(data)
            if not self._seen_input:
                self._question_parts.append(data)
            else:
                # 同一題內非 radio/checkbox 之後的文字（例如文字框前置說明）
                cleaned = clean_inline(data)
                if cleaned:
                    self._trailing_prefix = (
                        f"{self._trailing_prefix} {cleaned}".strip()
                        if self._trailing_prefix
                        else cleaned
                    )

    def close(self):
        self._finalize_row()
        super().close()


def parse_survey_form(html_text: str) -> dict:
    p = SurveyFormParser()
    p.feed(html_text)
    p.close()

    questions, text_defaults = _group_survey_fields(p.fields, default_radio_required=False)
    raw_text = html_to_text(html_text)
    if len(raw_text) > 8000:
        raw_text = raw_text[:8000]
    return {
        "form_action": p.form_action,
        "hidden_fields": p.hidden_fields,
        "submit_button": p.submit_button,
        "text_defaults": text_defaults,
        "questions": questions,
        "raw_text": raw_text,
    }


_LEARNING_DONE_PATTERNS = (
    "已完成填寫",
    "已經填寫",
    "已填寫",
    "填寫完成",
    "填寫完畢",
    "已填答",
    "感謝您填寫",
    "感謝您的填寫",
    "感謝填寫",
    "無法再填",
    "不可重複",
    "無法重複",
    "重複填寫",
)


def _extract_learning_script_status(html_text: str) -> str:
    """抽取 learning_survey 頁面 script 裡的狀態提示（如 var text = "尚未填寫!!"）。"""
    m = re.search(r'var\s+text\s*=\s*["\']([^"\']+)["\']', html_text)
    if m:
        return clean_inline(m.group(1))
    return ""


def _text_indicates_learning_done(text: str) -> bool:
    if not text:
        return False
    # 排除「尚未填寫」「未填寫」等未完成字樣
    cleaned = re.sub(r"尚未填寫|未填寫|還沒填寫|還未填寫", "", text)
    return any(kw in cleaned for kw in _LEARNING_DONE_PATTERNS)


def detect_learning_survey_done(html_text: str, parsed_form: dict = None) -> tuple:
    """判斷一年級學習成效問卷頁面是否已填寫／無法再填，回傳 (is_done, message)。"""
    form_data = parsed_form if parsed_form is not None else parse_learning_survey_form(html_text)
    has_questions = bool(form_data.get("questions"))
    has_submit = bool(form_data.get("submit_button"))

    script_status = _extract_learning_script_status(html_text)
    plain = html_to_text(html_text)
    alert_msgs = " ".join(
        clean_inline(m.group(1))
        for m in re.finditer(r'alert\s*\(\s*["\']([^"\']+)["\']\s*\)', html_text, re.I)
    )

    if script_status and _text_indicates_learning_done(script_status):
        if not has_submit or not has_questions:
            return True, script_status
    if not has_questions or not has_submit:
        combined = "\n".join(x for x in (script_status, alert_msgs, plain) if x)
        if _text_indicates_learning_done(combined):
            for ln in combined.split("\n"):
                if _text_indicates_learning_done(ln):
                    return True, ln.strip()
            return True, "頁面顯示一年級學習成效問卷已完成填寫。"
    return False, ""


class LearningSurveyFormParser(HTMLParser):
    """解析一年級學習成效問卷（wap_000600A.asp）：題目列與選項列交替、可能漏寫 </tr>。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._in_form = False
        self._has_form = False
        self.form_action = ""
        self.form_onsubmit = ""
        self.hidden_fields = {}
        self.submit_button = None
        self.fields = []

        self._current_section = ""
        self._blue_font_stack = []
        self._section_parts = []

        self._in_tr = False
        self._row_has_input = False
        self._row_text_parts = []
        self._last_question_text = ""

        self._pending_label_field = None
        self._pending_label_parts = []
        self._trailing_prefix = ""

        self._in_select = None
        self._in_option = False
        self._opt_val = ""
        self._opt_parts = []

        self._in_textarea = None
        self._ta_parts = []

    def _flush_pending_label(self) -> None:
        if self._pending_label_field is not None:
            raw = "".join(self._pending_label_parts)
            label, trailing = _split_inline_label_and_trailing(raw)
            self._pending_label_field["label"] = label
            self._trailing_prefix = trailing
            self._pending_label_field = None
            self._pending_label_parts = []

    def _flush_section_parts(self) -> None:
        sec = clean_inline("".join(self._section_parts))
        if sec:
            self._current_section = sec
        self._section_parts = []

    def _finalize_row(self) -> None:
        self._flush_pending_label()
        if self._section_parts:
            self._flush_section_parts()
        if self._in_tr and not self._row_has_input:
            txt = clean_inline("".join(self._row_text_parts))
            if txt:
                self._last_question_text = txt
        self._in_tr = False
        self._row_has_input = False
        self._row_text_parts = []
        self._blue_font_stack = []
        self._section_parts = []
        self._trailing_prefix = ""

    def _accept_field(self) -> bool:
        return self._in_form or not self._has_form

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        adict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        if t in ("script", "style"):
            self._skip += 1
            return
        if self._skip > 0:
            return

        if t == "form":
            self._finalize_row()
            if not self._has_form:
                self._has_form = True
                self._in_form = True
                self.form_action = adict.get("action", "").strip()
                self.form_onsubmit = adict.get("onsubmit", "").strip()
            return

        if t == "tr":
            self._finalize_row()
            self._in_tr = True
            return

        if t in ("td", "th"):
            self._flush_pending_label()
            self._blue_font_stack = []
            self._section_parts = []
            return

        if t == "font":
            color = adict.get("color", "").strip().lower()
            size = adict.get("size", "").strip()
            is_blue_header = (color == "blue") and (size in ("+1", "+2", "4", "5", ""))
            self._blue_font_stack.append(is_blue_header)
            if is_blue_header:
                self._section_parts = []
            return

        if t in ("br", "p", "div"):
            self._flush_pending_label()
            if t == "br" and self._in_tr and not self._row_has_input and self._row_text_parts:
                self._row_text_parts.append(" ")
            return

        if t == "input":
            self._flush_pending_label()
            itype = adict.get("type", "text").lower().strip()
            name = adict.get("name", "").strip()
            val = adict.get("value", "")

            if itype == "hidden":
                if self._in_form and name:
                    self.hidden_fields[name] = val
                return
            if itype == "submit":
                if self._in_form and self.submit_button is None and (name or val):
                    self.submit_button = {"name": name, "value": val}
                return
            if itype in ("button", "reset", "image"):
                return
            if not name or not self._accept_field():
                return

            norm_type = "text" if itype not in ("radio", "checkbox") else itype
            if not self._row_has_input:
                row_q = clean_inline("".join(self._row_text_parts))
                if row_q:
                    self._last_question_text = row_q
            self._row_has_input = True
            field = {
                "name": name,
                "type": norm_type,
                "value": val,
                "label": "",
                "question": self._last_question_text,
                "section": self._current_section,
                "div_id": "",
                "inline_prefix": self._trailing_prefix if norm_type == "text" else "",
                "required": "required" in adict,
            }
            self._trailing_prefix = ""
            self.fields.append(field)
            if norm_type in ("radio", "checkbox"):
                self._pending_label_field = field
                self._pending_label_parts = []
            return

        if t == "textarea":
            self._flush_pending_label()
            name = adict.get("name", "").strip()
            if name and self._accept_field():
                if not self._row_has_input:
                    row_q = clean_inline("".join(self._row_text_parts))
                    if row_q:
                        self._last_question_text = row_q
                self._row_has_input = True
                self._in_textarea = {
                    "name": name,
                    "type": "textarea",
                    "value": "",
                    "question": self._last_question_text,
                    "section": self._current_section,
                    "div_id": "",
                    "required": "required" in adict,
                }
                self._ta_parts = []
                self._trailing_prefix = ""
            return

        if t == "select":
            self._flush_pending_label()
            name = adict.get("name", "").strip()
            if name and self._accept_field():
                if not self._row_has_input:
                    row_q = clean_inline("".join(self._row_text_parts))
                    if row_q:
                        self._last_question_text = row_q
                self._row_has_input = True
                self._in_select = {
                    "name": name,
                    "type": "select",
                    "options": [],
                    "question": self._last_question_text,
                    "section": self._current_section,
                    "div_id": "",
                    "required": "required" in adict,
                }
                self._trailing_prefix = ""
            return

        if t == "option" and self._in_select is not None:
            self._in_option = True
            self._opt_val = adict.get("value", "")
            self._opt_parts = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("script", "style"):
            if self._skip > 0:
                self._skip -= 1
            return
        if self._skip > 0:
            return

        if t == "form":
            self._finalize_row()
            self._in_form = False
            return
        if t == "font":
            if self._blue_font_stack:
                was_blue = self._blue_font_stack.pop()
                if was_blue:
                    self._flush_section_parts()
            return
        if t == "option" and self._in_select is not None and self._in_option:
            self._in_select["options"].append({
                "value": self._opt_val,
                "label": clean_inline("".join(self._opt_parts)),
            })
            self._in_option = False
            return
        if t == "select" and self._in_select is not None:
            self.fields.append(self._in_select)
            self._in_select = None
            return
        if t == "textarea" and self._in_textarea is not None:
            self._in_textarea["value"] = "".join(self._ta_parts)
            self.fields.append(self._in_textarea)
            self._in_textarea = None
            self._ta_parts = []
            return
        if t in ("td", "th", "p"):
            self._flush_pending_label()
            return
        if t == "tr":
            self._finalize_row()

    def handle_data(self, data):
        if self._skip > 0:
            return
        if self._in_option:
            self._opt_parts.append(data)
            return
        if self._in_textarea is not None:
            self._ta_parts.append(data)
            return
        if self._pending_label_field is not None:
            self._pending_label_parts.append(data)
            return
        if self._in_tr:
            if self._blue_font_stack and self._blue_font_stack[-1]:
                self._section_parts.append(data)
            elif not self._row_has_input:
                self._row_text_parts.append(data)

    def close(self):
        self._finalize_row()
        super().close()


# 依真站 wap_000600A.js（wap_000600fun）：全部 125 題 contXXX 單選皆為必填，
# 送出前會把選取的 radio 值寫入對應的 hidden 欄位 cont_noXXX。
# 頁面另含 5 個未出現在 JS 也無輸入框的 hidden（cont_no1083/1165/2017/2027/6101），照原值保留。
_LEARNING_CONT_RE = re.compile(r"^cont(\d+)$", re.I)
LEARNING_SURVEY_REQUIRED_FIELDS = frozenset(
    [f"cont{n}" for n in range(101, 111)]
    + [f"cont{n}" for n in range(201, 230)]
    + [f"cont{n}" for n in range(301, 325)]
    + [f"cont{n}" for n in range(401, 413)]
    + [f"cont{n}" for n in range(501, 511)]
    + [f"cont{n}" for n in range(601, 607)]
    + [f"cont{n}" for n in range(701, 710)]
    + [f"cont{n}" for n in range(801, 826)]
)


def parse_learning_survey_form(html_text: str) -> dict:
    p = LearningSurveyFormParser()
    p.feed(html_text)
    p.close()

    questions, text_defaults = _group_survey_fields(p.fields, default_radio_required=False)
    hidden_lower = {k.lower() for k in p.hidden_fields}
    for q in questions:
        if q.get("type") == "radio":
            qname = q.get("name", "")
            m_cont = _LEARNING_CONT_RE.match(qname)
            if (
                qname.lower() in LEARNING_SURVEY_REQUIRED_FIELDS
                or (m_cont and f"cont_no{m_cont.group(1)}" in hidden_lower)
            ):
                q["required"] = True

    title = ""
    m_title = re.search(r"<b>([^<]*學習成效問卷[^<]*)</b>", html_text, re.I)
    if m_title:
        title = clean_inline(m_title.group(1))
    if not title:
        m_t2 = re.search(r"<title>([^<]+)</title>", html_text, re.I)
        if m_t2:
            title = clean_inline(m_t2.group(1))

    return {
        "title": title,
        "year": p.hidden_fields.get("setyear", ""),
        "term": p.hidden_fields.get("setterm", ""),
        "status": _extract_learning_script_status(html_text),
        "form_action": p.form_action,
        "form_onsubmit": p.form_onsubmit,
        "hidden_fields": p.hidden_fields,
        "submit_button": p.submit_button,
        "text_defaults": text_defaults,
        "questions": questions,
    }


def _extract_rel_path(base_url: str, final_url: str, fallback: str) -> str:
    """從完整 URL 取出相對於 Wapp/ 的路徑。"""
    if not final_url:
        return fallback
    b_path = urllib.parse.urlparse(base_url).path
    if not b_path.endswith("/"):
        b_path += "/"
    f_path = urllib.parse.urlparse(final_url).path
    if f_path.lower().startswith(b_path.lower()):
        rel = f_path[len(b_path):]
        if rel:
            return rel
    return fallback


def _resolve_form_action(page_rel_path: str, raw_action: str) -> str:
    """將表單 action 解析為相對於 Wapp/ 的站內路徑。"""
    act = (raw_action or "").strip()
    if not act:
        return page_rel_path
    if "://" in act or act.startswith("//") or act.startswith("/"):
        raise NetregError("invalid_path", f"表單 action 路徑不合法：{act}")
    resolved = urllib.parse.urljoin(page_rel_path, act)
    resolved = resolved.split("?", 1)[0].split("#", 1)[0].lstrip("/")
    if ".." in resolved:
        raise NetregError("invalid_path", f"表單 action 包含路徑遍歷：{act}")
    return resolved


def _canonical_questions_for_hash(questions: list) -> list:
    """正規化題目結構以計算穩定的快照雜湊。"""
    out = []
    for q in questions:
        qtype = q.get("type", "")
        if qtype == "radio":
            out.append({
                "name": q.get("name", ""),
                "type": "radio",
                "question": q.get("question", ""),
                "options": [
                    {"value": o.get("value", ""), "label": o.get("label", "")}
                    for o in q.get("options", [])
                ],
                "required": bool(q.get("required")),
            })
        elif qtype == "multi":
            out.append({
                "group": q.get("group", ""),
                "type": "multi",
                "question": q.get("question", ""),
                "options": [
                    {
                        "name": o.get("name", ""),
                        "value": o.get("value", ""),
                        "label": o.get("label", ""),
                    }
                    for o in q.get("options", [])
                ],
                "other_text": q.get("other_text"),
                "required": bool(q.get("required")),
            })
        elif qtype == "select":
            out.append({
                "name": q.get("name", ""),
                "type": "select",
                "question": q.get("question", ""),
                "options": [
                    {"value": o.get("value", ""), "label": o.get("label", "")}
                    for o in q.get("options", [])
                ],
                "required": bool(q.get("required")),
            })
        else:
            out.append({
                "name": q.get("name", ""),
                "type": qtype,
                "question": q.get("question", ""),
                "required": bool(q.get("required")),
            })
    return out


def _build_survey_submission(
    form_parsed: dict,
    answers: dict,
    check_required: bool = False,
    mirror_cont_no: bool = False,
) -> dict:
    """驗證 answers（僅接受選項文字）、建立完整送出欄位與摘要清單。"""
    if not isinstance(answers, dict):
        raise NetregError("invalid_answers", "answers 必須為 JSON 物件（字典）。")

    questions = form_parsed.get("questions", [])
    hidden_fields = form_parsed.get("hidden_fields", {})
    text_defaults = form_parsed.get("text_defaults", {})
    submit_button = form_parsed.get("submit_button")
    hidden_lower_map = {k.lower(): k for k in hidden_fields}

    known_keys = set()
    for q in questions:
        if q["type"] == "multi":
            known_keys.add(q["group"])
            if q.get("other_text"):
                known_keys.add(q["other_text"])
        else:
            known_keys.add(q["name"])

    unknown = sorted(k for k in answers.keys() if k not in known_keys)
    if unknown:
        raise NetregError(
            "invalid_answers",
            f"answers 包含未知的題目欄位：{', '.join(unknown)}",
            extra={"unknown_fields": unknown},
        )

    # 1. 保留表單內所有 hidden 原值與文字欄位預設值
    post_fields = dict(hidden_fields)
    for tname, tdef in text_defaults.items():
        post_fields[tname] = tdef

    answered_lines = []
    unanswered = []
    missing_required = []

    for q in questions:
        qtype = q["type"]
        q_label = q.get("question", "")
        section = q.get("section", "")

        if qtype == "radio":
            name = q["name"]
            raw_val = answers.get(name)
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                unanswered.append({"field": name, "section": section, "question": q_label})
                if check_required and q.get("required"):
                    missing_required.append({"field": name, "section": section, "question": q_label})
                continue
            if not isinstance(raw_val, str):
                raise NetregError(
                    "invalid_answers",
                    f"單選題 {name}（{q_label}）的答案必須為選項文字字串。",
                    extra={"field": name},
                )
            chosen_text = raw_val.strip()
            matched = None
            for opt in q.get("options", []):
                if opt["label"] == chosen_text:
                    matched = opt
                    break
            if matched is None:
                allowed_labels = [o["label"] for o in q.get("options", [])]
                raise NetregError(
                    "invalid_option",
                    f"題目 {name}（{q_label}）的選項文字「{chosen_text}」不在可選項目中（請使用選項文字，不可使用代碼）。可選：{'、'.join(allowed_labels)}",
                    extra={
                        "field": name,
                        "question": q_label,
                        "given": chosen_text,
                        "allowed_labels": allowed_labels,
                    },
                )
            post_fields[name] = matched["value"]
            if mirror_cont_no:
                m_cont = _LEARNING_CONT_RE.match(name)
                if m_cont:
                    suffix = m_cont.group(1)
                    hidden_key = hidden_lower_map.get(f"cont_no{suffix}")
                    if hidden_key is not None:
                        post_fields[hidden_key] = matched["value"]
                    elif name.lower() in LEARNING_SURVEY_REQUIRED_FIELDS:
                        post_fields[f"cont_no{suffix}"] = matched["value"]
            answered_lines.append(f"{q_label}：{matched['label']}")

        elif qtype == "multi":
            group = q["group"]
            raw_val = answers.get(group)
            other_name = q.get("other_text")
            other_raw = answers.get(other_name) if other_name else None
            other_str = ""
            if other_raw is not None:
                if not isinstance(other_raw, str):
                    raise NetregError(
                        "invalid_answers",
                        f"文字欄位 {other_name} 的答案必須為字串。",
                        extra={"field": other_name},
                    )
                other_str = other_raw.strip()
                post_fields[other_name] = other_str

            selected_labels = []
            if raw_val is not None:
                if not isinstance(raw_val, list):
                    raise NetregError(
                        "invalid_answers",
                        f"複選題 {group}（{q_label}）的答案必須為選項文字陣列（list）。",
                        extra={"field": group},
                    )
                opt_by_label = {o["label"]: o for o in q.get("options", [])}
                allowed_labels = [o["label"] for o in q.get("options", [])]
                seen_opts = set()
                for item in raw_val:
                    if not isinstance(item, str) or not item.strip():
                        raise NetregError(
                            "invalid_answers",
                            f"複選題 {group}（{q_label}）的每個選項必須為非空文字字串。",
                            extra={"field": group},
                        )
                    lbl = item.strip()
                    if lbl not in opt_by_label:
                        raise NetregError(
                            "invalid_option",
                            f"複選題 {group}（{q_label}）的選項文字「{lbl}」不在可選項目中。可選：{'、'.join(allowed_labels)}",
                            extra={
                                "field": group,
                                "question": q_label,
                                "given": lbl,
                                "allowed_labels": allowed_labels,
                            },
                        )
                    opt = opt_by_label[lbl]
                    if opt["name"] not in seen_opts:
                        seen_opts.add(opt["name"])
                        post_fields[opt["name"]] = opt["value"]
                        selected_labels.append(lbl)

            if not selected_labels and not other_str:
                unanswered.append({"field": group, "section": section, "question": q_label})
                if check_required and q.get("required"):
                    missing_required.append({"field": group, "section": section, "question": q_label})
            else:
                ans_desc = "、".join(selected_labels) if selected_labels else ""
                if other_str:
                    ans_desc = f"{ans_desc}（其他：{other_str}）" if ans_desc else f"其他：{other_str}"
                answered_lines.append(f"{q_label}：{ans_desc}")

        elif qtype == "select":
            name = q["name"]
            raw_val = answers.get(name)
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                unanswered.append({"field": name, "section": section, "question": q_label})
                if check_required and q.get("required"):
                    missing_required.append({"field": name, "section": section, "question": q_label})
                continue
            if not isinstance(raw_val, str):
                raise NetregError("invalid_answers", f"下拉題 {name} 的答案必須為選項文字字串。", extra={"field": name})
            chosen_text = raw_val.strip()
            matched = None
            for opt in q.get("options", []):
                if opt["label"] == chosen_text:
                    matched = opt
                    break
            if matched is None:
                allowed_labels = [o["label"] for o in q.get("options", [])]
                raise NetregError(
                    "invalid_option",
                    f"題目 {name}（{q_label}）的選項文字「{chosen_text}」不在可選項目中。可選：{'、'.join(allowed_labels)}",
                    extra={
                        "field": name,
                        "question": q_label,
                        "given": chosen_text,
                        "allowed_labels": allowed_labels,
                    },
                )
            post_fields[name] = matched["value"]
            answered_lines.append(f"{q_label}：{matched['label']}")

        else:
            # text / textarea
            name = q["name"]
            raw_val = answers.get(name)
            if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
                unanswered.append({"field": name, "section": section, "question": q_label})
                if check_required and q.get("required"):
                    missing_required.append({"field": name, "section": section, "question": q_label})
                continue
            if not isinstance(raw_val, str):
                raise NetregError("invalid_answers", f"文字題 {name} 的答案必須為字串。", extra={"field": name})
            txt = raw_val.strip()
            post_fields[name] = txt
            answered_lines.append(f"{q_label}：{txt}")

    if check_required and missing_required:
        preview = "；".join(f"{m['field']}（{m['question']}）" for m in missing_required[:10])
        if len(missing_required) > 10:
            preview += f"…等共 {len(missing_required)} 題"
        raise NetregError(
            "missing_required",
            f"尚有 {len(missing_required)} 題必填未填寫，無法準備送出：{preview}",
            extra={
                "missing_count": len(missing_required),
                "missing": missing_required,
            },
        )

    if submit_button and submit_button.get("name"):
        post_fields[submit_button["name"]] = submit_button.get("value", "")

    return {
        "post_fields": post_fields,
        "answered_lines": answered_lines,
        "unanswered": unanswered,
    }


def _resolve_survey_target(cli: NetregClient, key: str) -> tuple:
    """抓取問卷列表並解析目標 survey_key，回傳 (target_dict, error_dict_or_None)。"""
    key = str(key or "").strip()
    if not key:
        return None, {"ok": False, "error": "invalid_param", "message": "必須提供 survey_key。"}

    _, list_body = cli.get("wap_13/wap_130100.asp")
    parsed_list = parse_surveys(list_body, "wap_13/wap_130100.asp")
    if not parsed_list.get("ok"):
        return None, parsed_list
    if parsed_list.get("empty"):
        return None, {"ok": False, "error": "not_found", "message": parsed_list.get("message", "目前無問卷")}

    surveys = parsed_list["data"]["surveys"]
    if "|" in key:
        matches = [s for s in surveys if s["survey_key"] == key]
    else:
        matches = [s for s in surveys if s["course_code"] == key]
        if len(matches) > 1:
            return None, {
                "ok": False,
                "error": "ambiguous_course_code",
                "message": f"課號 {key} 對應多位老師，請指定完整的 survey_key（<課號>|<教師碼>）。",
                "candidates": [
                    {
                        "survey_key": m["survey_key"],
                        "course_code": m["course_code"],
                        "course_name": m["course_name"],
                        "teacher": m["teacher"],
                        "status": m["status"],
                        "done": m["done"],
                    }
                    for m in matches
                ],
            }

    if not matches:
        return None, {"ok": False, "error": "not_found", "message": f"找不到問卷：{key}"}

    target = matches[0]
    if target["done"]:
        return None, {
            "ok": False,
            "error": "already_done",
            "message": "該問卷已填寫，目前不開放修改已填寫的問卷。",
            "survey_key": target["survey_key"],
        }

    return target, None


# ---------------------------------------------------------------- MCP 工具定義

_ISU_MAX_BYTES = 8 * 1024 * 1024
_NUXT_MAX_NODES = 200_000
_TEXT = {"type": "string"}
_ISU = {
    "isu_announcements": ("announcement", "查詢官網最新一頁的校園公告。",
                          {"unit": {**_TEXT, "description": "只在最新一頁的公告內比對完整單位名稱。"},
                           "keyword": {**_TEXT, "description": "只在最新一頁的公告內搜尋標題關鍵字。"}}),
    "isu_announcement_units": ("announcement", "列出公告單位。", {}),
    "isu_news": ("news", "查詢官網最新一頁的校園新聞。", {}),
    "isu_activities": ("activity", "列出官網各年度活動。", {}),
    "isu_calendar": ("calendar", "查詢目前行事曆，依西元起始年或民國學年及名稱篩選。",
                     {"year": {"type": ["integer", "string"]}, "keyword": _TEXT}),
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _isu_get(cli, source):
    # 官網不用校務系統的 Cookie，也不跟隨轉址。
    if not re.fullmatch(r"/(?:announcement|news|activity|calendar)", source):
        raise NetregError("invalid_path", "不允許的官網路徑。")
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        opener.addheaders = [("User-Agent", UA)]
        cli.throttle()
        with opener.open("https://www.isu.edu.tw" + source, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(_ISU_MAX_BYTES + 1)
            if len(body) > _ISU_MAX_BYTES:
                raise NetregError("response_too_large", "官網回應超過大小限制。")
            return body.decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise NetregError("network_error", f"官網連線失敗（{type(exc).__name__}）。") from exc


def _nuxt_sections(body, prefix):
    match = re.search(r"""<script\b[^>]*\bid=["']__NUXT_DATA__["'][^>]*>(.*?)</script>""",
                      body, re.S | re.I)
    if not match:
        raise ValueError
    values = json.loads(match[1])

    cache = {}
    remaining = _NUXT_MAX_NODES

    def resolve(index, expand=True):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise NetregError("layout_changed", "官網 Nuxt 資料節點過多。")
        if type(index) is not int or index < 0:
            raise ValueError
        key = (index, expand)
        if key not in cache:
            cache[key] = decode(values[index], expand)
        return cache[key]

    def decode(value, expand):
        if isinstance(value, dict):
            if not expand:
                return value
            return {k: resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            if value and value[0] in ("Reactive", "ShallowReactive", "Ref", "ShallowRef"):
                return resolve(value[1], expand)
            return [resolve(v) for v in value]
        return value

    # 只展開需要的區塊，避開選單和其他狀態的循環參照。
    root = resolve(values[1]["data"], expand=False)
    for key, index in root.items():
        if key == prefix + "zh-TW" or (prefix == "eventSchedule" and
                                      re.fullmatch(r"eventSchedule\d{4}zh-TW", key)):
            section = resolve(index)
            if section["status"] is not True:
                raise ValueError
            yield section


def _isu_rows(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError
    return rows


def _isu_field(row, key):
    value = row[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _isu_link(row, path, default_domain=None):
    if row.get("url"):
        return _isu_field(row, "url")
    domain = default_domain if default_domain and not row.get("domain") else _isu_field(row, "domain")
    return f"https://{domain}/{path}/{_isu_field(row, 'page_link')}"


def _isu_schedule(sections):
    rows = []
    for section in sections:
        years = section["data"]
        if years == []:
            continue
        for months in years.values():
            for items in months.values():
                rows.extend(_isu_rows(items))
    return _isu_rows(rows)


def _isu_calendar(body, args):
    # 單筆沒有類別，使用 SSR 頁面勾選的 radio 對照類別清單。
    selected = next(tag for tag in re.findall(r"<input\b[^>]*>", body)
                    if 'name="calendar"' in tag and re.search(r"\schecked\b", tag))
    category_id = re.search(r'value="(\d+)"', selected)[1]
    categories = next(_nuxt_sections(body, "calendarCategory"))["data"]
    category = next(_isu_field(c, "name") for c in categories if str(c["id"]) == category_id)
    year = str(args.get("year") or "")
    academic = re.search(r'<button\b[^>]*aria-selected="true"[^>]*>\s*(\d+)學年', body)
    if year and len(year) < 4 and not academic:
        raise ValueError
    keyword = (args.get("keyword") or "").casefold()
    result = []
    for row in _isu_schedule(_nuxt_sections(body, "calendarItem")):
        start = _isu_field(row, "date_start")
        end = _isu_field(row, "date_end")
        name = _isu_field(row, "name")
        if year and year != (start[:4] if len(year) == 4 else academic[1]):
            continue
        if keyword in name.casefold():
            result.append(dict(date=start, date_end=end, name=name, category=category))
    return result


def _isu_tool(cli, name, args):
    source = "/"
    try:
        path, _, schema = _ISU[name]
        if (args.keys() - schema.keys()
                or any(args.get(k) is not None and not isinstance(args[k], str) for k in ("unit", "keyword"))
                or (args.get("year") is not None and not re.fullmatch(r"[1-9][0-9]{1,3}", str(args["year"])))):
            raise NetregError("invalid_param", "請檢查官網查詢參數。")
        source = "/" + path
        body = _isu_get(cli, source)
        if name == "isu_announcement_units":
            units = next(_nuxt_sections(body, "campusNewsUnit"))["data"]
            items = []
            for unit in _isu_rows(units):
                unit_id = unit["id"]
                if type(unit_id) is not int:
                    unit_id = _isu_field(unit, "id")
                items.append(dict(id=unit_id, name=_isu_field(unit, "name")))
            return _ok(items, source)
        if name == "isu_calendar":
            return _ok(_isu_calendar(body, args), source)
        if name == "isu_activities":
            events = _isu_schedule(_nuxt_sections(body, "eventSchedule"))
            return _ok([dict(title=_isu_field(r, "title"), date_start=_isu_field(r, "event_date_start"),
                             date_end=_isu_field(r, "event_date_end"), url=_isu_link(r, "activity"))
                        for r in events], source)

        section = next(_nuxt_sections(body, "newsList"))
        total = section["total"]
        if type(total) is not int or total < 0:
            raise ValueError
        items = []
        rows = _isu_rows(section["data"])
        for row in rows:
            item = dict(title=_isu_field(row, "title"), date=_isu_field(row, "post_date"),
                        url=_isu_link(row, "news", "www.isu.edu.tw" if name == "isu_news" else None))
            if name == "isu_news":
                item["category"] = _isu_field(row, "category")
            else:
                item["unit"] = _isu_field(row, "websiteName")
                if args.get("unit") and args["unit"] != item["unit"]:
                    continue
                if (args.get("keyword") or "").casefold() not in item["title"].casefold():
                    continue
            items.append(item)
        scope = f"只含官網最新一頁（本次 {len(rows)} 則）"
        if name == "isu_announcements":
            scope += f"，unit 與 keyword 只在這 {len(rows)} 則內篩選"
        return _ok(items, source, total=total, scope=scope, page_url="https://www.isu.edu.tw" + source)
    except NetregError:
        raise
    except Exception as exc:
        hint = "官網 Nuxt 資料缺漏或格式已變更。"
        raise NetregError("layout_changed", hint, {"source": source, "hint": hint}) from exc


TOOLS = [
    *[{"name": name, "description": description,
       "inputSchema": {"type": "object", "properties": properties, "additionalProperties": False}}
      for name, (_, description, properties) in _ISU.items()],
    {'name': 'netreg_syllabus', 'description': '查一門課的授課計畫（課綱）：每週進度、期中期末週次、評分比例、教材、課堂規定、AI 使用規則。課號可從 netreg_timetable 或 netreg_course_search 取得。', 'inputSchema': {'type': 'object', 'properties': {'course_code': {'type': 'string', 'description': '課號，例 A0321110'}, 'year': {'type': 'string', 'description': '民國學年，例 115；省略為本學期'}, 'term': {'type': 'string', 'description': '1、2、3 暑修、4 寒修；省略為本學期'}}, 'required': ['course_code'], 'additionalProperties': False}},
    {'name': 'netreg_course_search', 'description': '用課名、課號、老師、系所代碼或課綱關鍵字找全校日間部課程，回傳時間、教室、人數、老師職號。', 'inputSchema': {'type': 'object', 'properties': {'course_name': {'type': 'string', 'description': '課名，可只打一部分'}, 'course_code': {'type': 'string', 'description': '課號'}, 'teacher': {'type': 'string', 'description': '老師姓名'}, 'dept_no': {'type': 'string', 'description': '系所代碼，例 03 資工系'}, 'keyword': {'type': 'string', 'description': '課綱關鍵字'}, 'page': {'type': 'integer', 'minimum': 1}, 'year': {'type': 'string', 'description': '民國學年，例 115；省略為本學期'}, 'term': {'type': 'string', 'description': '1、2、3 暑修、4 寒修；省略為本學期'}}, 'required': [], 'additionalProperties': False}},
    {'name': 'netreg_office_hours', 'description': '查老師的 Office Hour、研究室與授課時段。職號從 netreg_course_search 的 teacher_no 取得。', 'inputSchema': {'type': 'object', 'properties': {'teacher_no': {'type': 'string', 'description': '老師職號'}, 'year': {'type': 'string', 'description': '民國學年，例 115；省略為本學期'}, 'term': {'type': 'string', 'description': '1、2、3 暑修、4 寒修；省略為本學期'}}, 'required': ['teacher_no'], 'additionalProperties': False}},
    {
        "name": "netreg_timetable",
        "description": "查詢當學期個人課表（學年學期、星期、節次、時間、課名、教室、老師、課號）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_my_courses",
        "description": "查詢當學期選課清單（課號、課名、學分、必選修、老師、時間教室）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_scores",
        "description": "查詢當學期或歷年成績。未開放時回 not_open，無資料時回 empty。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "term": {
                    "type": "string",
                    "enum": ["current", "history"],
                    "default": "current",
                    "description": "current=當學期成績，history=歷年成績",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_absence",
        "description": "查詢請假、曠課、獎懲統計與明細。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_warnings",
        "description": "查詢當學期期中預警課程清單。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_fee",
        "description": "查詢繳費單清單（學期、項目、金額、繳費狀態）與繳費證明單連結（不自動下載）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_register_status",
        "description": "查詢當學期註冊狀態與繳款明細。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_leave_list",
        "description": "查詢請假時數上限、累計時數與既有假單列表。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_surveys",
        "description": "查詢教學意見調查問卷列表（含 survey_key、課號、課名、老師、填寫狀態）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_course_stop_list",
        "description": "查詢課程期中停修是否在申請期間與可停修課程列表。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_bulletin",
        "description": "查詢應用資訊系統公告（標題、內容、日期、單位、連結）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bulletin_type": {
                    "type": "string",
                    "enum": ["cc"],
                    "default": "cc",
                    "description": "公告類別，目前僅支援 cc",
                },
                "type": {
                    "type": "string",
                    "enum": ["cc"],
                    "description": "bulletin_type 的別名，目前僅支援 cc",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_tutor",
        "description": "查詢導師姓名、系所、研究室、聯絡信箱、系教官與 Office Hour。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_page",
        "description": "讀取白名單內任一查詢頁的純文字內容（上限 20000 字），禁止外站網址與黑名單路徑。沒有專用工具的頁面用這個讀：我的學號 wap_00/wap_000011.asp；學籍資料異動查詢 wap_00/wap_000040.asp；我要問問題（課業問題與老師回覆） wap_00/wap_000120.asp；我的證照資料 wap_00/wap_000450.asp；UCAN 施測結果 wap_00/wap_000710.asp；獎狀查詢 wap_11/wap_110130.asp；授課計畫查詢（條件頁） wap_13/wap_130020.asp；教學意見調查完成率 wap_13/wap_130090.asp；服務教育專區 wap_13/wap_130099.asp；教師 Office Hour（條件頁） wap_13/wap_130130.asp；學分學程申請狀態 wap_13/wap_130260.asp；特色領域修課情況 wap_13/wap_130270.asp；服務教育（一） wap_13/wap_130391.asp；服務教育（二） wap_13/wap_130392.asp；教室使用查詢（條件頁） wap_13/wap_130600.asp；學雜費補助方案狀態 wap_24/wap_240020.asp；學分預審（條件頁） wap_40/wap_400700.asp。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "相對 Wapp/ 的站內查詢路徑，例如 wap_12/wap_120010.asp",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_open_survey",
        "description": "打開一份尚未填寫的教學意見調查問卷，回傳題目與選項結構（每選項含 value 與 label，複選 checkbox 合併成 multi 群組；不送出答案）。若同課號有多位老師須傳入完整 survey_key (<crcode>|<teachcode>)。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "survey_key": {
                    "type": "string",
                    "description": "由 netreg_surveys 取得的 <crcode>|<teachcode>（若該課號僅單一老師也可只傳課號）",
                },
            },
            "required": ["survey_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_prepare_survey",
        "description": "準備送出教學意見調查問卷（只讀，不送出答案）。answers 一律用選項顯示文字對應（不接受 L1~L5 代碼），複選題以群組代號為 key 傳選項文字陣列，文字題以欄位名為 key 傳字串；未填題留空並列於摘要，回傳白話摘要與確認碼（irreversible: false）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "survey_key": {
                    "type": "string",
                    "description": "由 netreg_surveys 取得的 <crcode>|<teachcode>（若該課號僅單一老師也可只傳課號）",
                },
                "answers": {
                    "type": "object",
                    "description": "題目答案對應表：單選 {\"<radio name>\": \"非常同意\"}、複選 {\"<group>\": [\"師生晤談\"]}、文字 {\"<text name>\": \"文字\"}",
                },
            },
            "required": ["survey_key", "answers"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_survey",
        "description": "送出教學意見調查問卷（需確認碼與重述完整 survey_key；重開表單驗快照、消耗確認碼、單次送出後重抓問卷列表驗證已變為已填寫）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string", "description": "由 netreg_prepare_survey 取得的確認碼"},
                "survey_key": {"type": "string", "description": "重述 prepare 階段回傳的完整 survey_key (<crcode>|<teachcode>)"},
            },
            "required": ["confirm_id", "survey_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_open_learning_survey",
        "description": "開啟一年級學習成效問卷（GET wap_00/wap_000600.asp 並跟隨導向至 wap_000600A.asp），回傳所有題目與選項結構（含 value/label 與是否必填）。若已填寫回 already_done，版面異常回 layout_changed。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_prepare_learning_survey",
        "description": "準備送出一年級學習成效問卷（只讀，不送出答案）。answers 一律用選項顯示文字對應（不接受代碼）；檢查所有必填題後組出完整表單欄位，回傳白話摘要與確認碼（irreversible: true）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "answers": {
                    "type": "object",
                    "description": "題目答案對應表：{\"cont101\": \"前10%\", ...}，所有必填題皆須提供對應的選項文字",
                },
            },
            "required": ["answers"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_learning_survey",
        "description": "送出一年級學習成效問卷（需確認碼；重抓問卷頁驗快照、消耗確認碼、單次送出至 wap_00/wap_000601.asp 後重抓驗證已填寫）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string", "description": "由 netreg_prepare_learning_survey 取得的確認碼"},
            },
            "required": ["confirm_id"],
            "additionalProperties": False,
        },
    },
    # ---- 以下為尚未開放、回 not_ready 的寫入工具草案----
    {
        "name": "netreg_prepare_course_stop",
        "description": "[v1 尚未開放] 準備課程停修申請，產生摘要與確認碼。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_code": {"type": "string", "description": "欲停修課程代號"},
            },
            "required": ["course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_course_stop",
        "description": "[v1 尚未開放] 送出課程停修申請（不可逆，需確認碼與重述 course_code）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string"},
                "course_code": {"type": "string"},
            },
            "required": ["confirm_id", "course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_prepare_leave",
        "description": "[v1 尚未開放] 準備假單申請（表單欄位尚未取得）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "leave_type": {"type": "string", "description": "假別"},
                "leave_date": {"type": "string", "description": "請假日期"},
                "periods": {"type": "array", "items": {"type": "string"}, "description": "請假節次"},
                "reason": {"type": "string", "description": "請假事由"},
                "attachment_path": {"type": "string", "description": "可選附件路徑（限白名單資料夾）"},
            },
            "required": ["leave_type", "leave_date", "periods", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_leave",
        "description": "[v1 尚未開放] 送出假單申請（需確認碼與重述 leave_date）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string"},
                "leave_date": {"type": "string"},
            },
            "required": ["confirm_id", "leave_date"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_prepare_course_add",
        "description": "[v1 尚未開放] 準備加選課程（表單欄位尚未取得）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_code": {"type": "string"},
            },
            "required": ["course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_course_add",
        "description": "[v1 尚未開放] 送出加選課程（需確認碼與重述 course_code）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string"},
                "course_code": {"type": "string"},
            },
            "required": ["confirm_id", "course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_prepare_course_drop",
        "description": "[v1 尚未開放] 準備退選課程（不可逆，表單欄位尚未取得）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_code": {"type": "string"},
            },
            "required": ["course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_submit_course_drop",
        "description": "[v1 尚未開放] 送出退選課程（不可逆，需確認碼與重述 course_code）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string"},
                "course_code": {"type": "string"},
            },
            "required": ["confirm_id", "course_code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "netreg_prepare_course_confirm",
        "description": "[v1 尚未開放] 準備選課確認（表單欄位尚未取得）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "netreg_submit_course_confirm",
        "description": "[v1 尚未開放] 送出選課確認（需確認碼與重述 confirm_term）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string"},
                "confirm_term": {"type": "string"},
            },
            "required": ["confirm_id", "confirm_term"],
            "additionalProperties": False,
        },
    },
]

NOT_READY_REASONS = {
    "netreg_prepare_course_stop": "停修送出邏輯在外部 js/wap_130170.js，目前非申請期間且表單欄位未知，v1 尚未開放。",
    "netreg_submit_course_stop": "停修送出邏輯在外部 js/wap_130170.js，目前非申請期間且表單欄位未知，v1 尚未開放。",
    "netreg_prepare_leave": "表單欄位尚未取得",
    "netreg_submit_leave": "表單欄位尚未取得",
    "netreg_prepare_course_add": "表單欄位尚未取得",
    "netreg_submit_course_add": "表單欄位尚未取得",
    "netreg_prepare_course_drop": "表單欄位尚未取得",
    "netreg_submit_course_drop": "表單欄位尚未取得",
    "netreg_prepare_course_confirm": "表單欄位尚未取得",
    "netreg_submit_course_confirm": "表單欄位尚未取得",
}


# ---------------------------------------------------------------- 工具派發

_DEFAULT_CLIENT = None
_DEFAULT_STORE = ConfirmStore()


def get_default_client() -> NetregClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = NetregClient()
    return _DEFAULT_CLIENT


def _strip_survey_internal_fields(result: dict) -> dict:
    """回傳給外部前，隱藏不需暴露的內部表單細部欄位（保留 survey_key 等）。"""
    if not result.get("ok") or not isinstance(result.get("data"), dict):
        return result
    surveys = result["data"].get("surveys")
    if not isinstance(surveys, list):
        return result
    cleaned = []
    for s in surveys:
        cleaned.append({
            "survey_key": s["survey_key"],
            "course_code": s["course_code"],
            "course_name": s["course_name"],
            "teacher": s["teacher"],
            "status": s["status"],
            "done": s["done"],
            "button_label": s["button_label"],
        })
    return _ok(
        {"surveys": cleaned, "remaining_count": result["data"].get("remaining_count")},
        result["source"],
    )


def dispatch_tool(
    name: str,
    args: dict,
    client: NetregClient = None,
    store: ConfirmStore = None,
) -> dict:
    args = args or {}
    if name in NOT_READY_REASONS:
        return {"ok": False, "error": "not_ready", "why": NOT_READY_REASONS[name]}

    cli = client or get_default_client()
    st = store if store is not None else _DEFAULT_STORE
    cli.reset_call_budget()

    try:
        if name in _ISU:
            return _isu_tool(cli, name, args)

        if name in ("netreg_syllabus", "netreg_course_search", "netreg_office_hours"):
            return _academic_query(cli, name, args)

        if name == "netreg_timetable":
            _, body = cli.get("wap_13/wap_130430.asp")
            return parse_timetable(body, "wap_13/wap_130430.asp")

        if name == "netreg_my_courses":
            _, body = cli.get("wap_13/wap_130030.asp")
            res = parse_my_courses(body, "wap_13/wap_130030.asp")
            if not res.get("ok") and res.get("error") == "query_form_only":
                _, tt_body = cli.get("wap_13/wap_130430.asp")
                fb = parse_courses_from_table(tt_body, "wap_13/wap_130430.asp")
                if fb is not None:
                    fb["note"] = "wap_130030.asp 預設為查詢條件表單，已改由 wap_130430.asp 取得本學期選課清單。"
                    return fb
                return _layout_changed("wap_13/wap_130430.asp", "找不到選課清單表格。")
            return res

        if name == "netreg_scores":
            term = args.get("term", "current")
            if term == "current":
                path = "wap_11/wap_110010.asp"
            elif term == "history":
                path = "wap_11/wap_110020.asp"
            else:
                return {"ok": False, "error": "invalid_param", "message": "term 只支援 current 或 history。"}
            _, body = cli.get(path)
            return parse_scores(body, term, path)

        if name == "netreg_absence":
            _, body = cli.get("wap_13/wap_130040.asp")
            return parse_absence(body, "wap_13/wap_130040.asp")

        if name == "netreg_warnings":
            _, body = cli.get("wap_13/wap_130050.asp")
            return parse_warnings(body, "wap_13/wap_130050.asp")

        if name == "netreg_fee":
            _, body = cli.get("wap_14/wap_140020.asp")
            return parse_fee(body, "wap_14/wap_140020.asp")

        if name == "netreg_register_status":
            _, body = cli.get("wap_14/wap_140010.asp")
            return parse_register_status(body, "wap_14/wap_140010.asp")

        if name == "netreg_leave_list":
            _, body = cli.get("wap_30/wap_302100.asp")
            return parse_leave_list(body, "wap_30/wap_302100.asp")

        if name == "netreg_surveys":
            _, body = cli.get("wap_13/wap_130100.asp")
            return _strip_survey_internal_fields(parse_surveys(body, "wap_13/wap_130100.asp"))

        if name == "netreg_course_stop_list":
            _, body = cli.get("wap_13/wap_130170.asp")
            return parse_course_stop_list(body, "wap_13/wap_130170.asp")

        if name == "netreg_bulletin":
            btype = args.get("bulletin_type") or args.get("type") or "cc"
            if btype != "cc":
                return {"ok": False, "error": "invalid_param", "message": "bulletin_type 目前僅支援 cc。"}
            path = "bulletin_main.asp?bulletin_type=cc"
            _, body = cli.get(path)
            return parse_bulletin(body, path)

        if name == "netreg_tutor":
            _, body = cli.get("wap_00/wap_000080.asp")
            return parse_tutor(body, "wap_00/wap_000080.asp")

        if name == "netreg_page":
            norm_path = validate_page_path(args.get("path", ""))
            _, body = cli.get(norm_path)
            text = html_to_text(body)
            truncated = len(text) > PAGE_TEXT_LIMIT
            if truncated:
                text = text[:PAGE_TEXT_LIMIT]
            return _ok({"text": text, "truncated": truncated}, norm_path)

        if name == "netreg_open_survey":
            target, err = _resolve_survey_target(cli, args.get("survey_key", ""))
            if err is not None:
                return err

            fields = dict(target["form_fields"])
            expected_cmd = fields.get("command", "")
            _, form_html = netreg_open_form(
                cli,
                "wap_13/wap_130100.asp",
                fields,
                expected_command=expected_cmd,
                encoding="cp950",
            )
            form_parsed = parse_survey_form(form_html)
            if not form_parsed["questions"]:
                return _layout_changed("wap_13/wap_130100.asp", "開啟教學意見問卷後解析不到題目，表單版面可能已變更。")
            return _ok(
                {
                    "survey_key": target["survey_key"],
                    "course_code": target["course_code"],
                    "course_name": target["course_name"],
                    "teacher": target["teacher"],
                    "questions": form_parsed["questions"],
                    "raw_text": form_parsed["raw_text"],
                },
                "wap_13/wap_130100.asp",
            )

        if name == "netreg_prepare_survey":
            if "answers" not in args or not isinstance(args.get("answers"), dict):
                return {"ok": False, "error": "invalid_answers", "message": "必須提供 answers 物件。"}
            target, err = _resolve_survey_target(cli, args.get("survey_key", ""))
            if err is not None:
                return err

            open_fields = dict(target["form_fields"])
            expected_cmd = open_fields.get("command", "")
            _, form_html = netreg_open_form(
                cli,
                "wap_13/wap_130100.asp",
                open_fields,
                expected_command=expected_cmd,
                encoding="cp950",
            )
            form_parsed = parse_survey_form(form_html)
            if not form_parsed["questions"]:
                return _layout_changed("wap_13/wap_130100.asp", "開啟教學意見問卷後解析不到題目，表單版面可能已變更。")

            form_action = _resolve_form_action("wap_13/wap_130100.asp", form_parsed.get("form_action", ""))
            if form_action.lower() not in WRITE_POST_ALLOWLIST:
                return _layout_changed("wap_13/wap_130100.asp", f"問卷表單送出目標異常：{form_action}")

            built = _build_survey_submission(form_parsed, args["answers"], check_required=False)
            post_fields = built["post_fields"]
            answered_lines = built["answered_lines"]
            unanswered = built["unanswered"]

            page_state = {
                "survey_key": target["survey_key"],
                "done": False,
                "hidden_fields": form_parsed["hidden_fields"],
                "submit_button": form_parsed["submit_button"],
                "questions": _canonical_questions_for_hash(form_parsed["questions"]),
            }
            snap_hash = compute_snapshot_hash(form_action, post_fields, page_state)

            summary_parts = [
                f"即將送出教學意見調查問卷：{target['course_name']}（{target['course_code']}，授課老師：{target['teacher']}，survey_key={target['survey_key']}）。",
                "後果與撤回：送出後將寫入該門課教學意見問卷（不具名），於開放期間內仍可在網頁點選「修改問卷」更改（irreversible: false）。",
                f"已填題目（{len(answered_lines)} 題）：",
            ]
            if answered_lines:
                summary_parts.extend(f"- {ln}" for ln in answered_lines)
            else:
                summary_parts.append("- （無已填題目）")
            if unanswered:
                summary_parts.append(f"未填寫題目（共 {len(unanswered)} 題，將留空送出）：")
                summary_parts.extend(f"- [{u['field']}] {u['question']}" for u in unanswered)
            else:
                summary_parts.append("未填寫題目：無（全數已填）。")
            summary = "\n".join(summary_parts)

            rec = st.create(
                action="survey",
                key_field="survey_key",
                key_value=target["survey_key"],
                snapshot_hash=snap_hash,
                form_action=form_action,
                fields=post_fields,
                summary=summary,
                irreversible=False,
            )
            return {
                "ok": True,
                "confirm_id": rec.confirm_id,
                "action": "survey",
                "survey_key": target["survey_key"],
                "course_code": target["course_code"],
                "course_name": target["course_name"],
                "teacher": target["teacher"],
                "irreversible": False,
                "answered_count": len(answered_lines),
                "unanswered_count": len(unanswered),
                "unanswered": unanswered,
                "summary": summary,
                "next_step": f'請向使用者確認上述填答內容後，呼叫 netreg_submit_survey(confirm_id="{rec.confirm_id}", survey_key="{target["survey_key"]}") 送出。',
                "source": "wap_13/wap_130100.asp",
            }

        if name == "netreg_submit_survey":
            confirm_id = str(args.get("confirm_id") or "").strip()
            survey_key = str(args.get("survey_key") or "").strip()
            if not confirm_id or not survey_key:
                return {"ok": False, "error": "invalid_param", "message": "必須提供 confirm_id 與 survey_key。"}

            def _refetch_survey_snapshot() -> str:
                rec = st.peek(confirm_id)
                if rec is None:
                    return "__missing_confirm__"
                _, list_body = cli.get("wap_13/wap_130100.asp")
                parsed_list = parse_surveys(list_body, "wap_13/wap_130100.asp")
                if not parsed_list.get("ok") or parsed_list.get("empty"):
                    return "__list_unavailable__"
                matches = [s for s in parsed_list["data"]["surveys"] if s["survey_key"] == survey_key]
                if not matches:
                    return "__survey_missing__"
                fresh_target = matches[0]
                if fresh_target["done"]:
                    return "__already_done__"

                open_fields = dict(fresh_target["form_fields"])
                _, form_html = netreg_open_form(
                    cli,
                    "wap_13/wap_130100.asp",
                    open_fields,
                    expected_command=open_fields.get("command", ""),
                    encoding="cp950",
                )
                fresh_form = parse_survey_form(form_html)
                if not fresh_form["questions"]:
                    return "__form_layout_changed__"
                fresh_action = _resolve_form_action("wap_13/wap_130100.asp", fresh_form.get("form_action", ""))
                fresh_state = {
                    "survey_key": fresh_target["survey_key"],
                    "done": False,
                    "hidden_fields": fresh_form["hidden_fields"],
                    "submit_button": fresh_form["submit_button"],
                    "questions": _canonical_questions_for_hash(fresh_form["questions"]),
                }
                return compute_snapshot_hash(fresh_action, rec.fields, fresh_state)

            def _verify_survey_submitted(_resp_html: str) -> tuple:
                _, list_body = cli.get("wap_13/wap_130100.asp")
                parsed_list = parse_surveys(list_body, "wap_13/wap_130100.asp")
                if not parsed_list.get("ok") or parsed_list.get("empty"):
                    return False, "送出後無法解析問卷列表頁面。"
                matches = [s for s in parsed_list["data"]["surveys"] if s["survey_key"] == survey_key]
                if not matches:
                    return False, f"送出後於問卷列表中找不到 {survey_key}。"
                item = matches[0]
                status_ok = ("填寫" in item["status"]) and ("未填寫" not in item["status"])
                btn_ok = item["button_label"] == "修改問卷"
                if item["done"] and status_ok and btn_ok:
                    return True, f"已確認問卷 {survey_key} 狀態更新為「{item['status']}」（按鈕：{item['button_label']}）。"
                return False, f"問卷 {survey_key} 目前狀態仍為「{item['status']}」（按鈕：{item['button_label']}），尚未呈現已填寫。"

            out = execute_two_phase_submit(
                cli,
                st,
                confirm_id,
                "survey",
                survey_key,
                refetch_snapshot_fn=_refetch_survey_snapshot,
                verify_result_fn=_verify_survey_submitted,
                encoding="cp950",
            )
            out.setdefault("survey_key", survey_key)
            out.setdefault("source", "wap_13/wap_130100.asp")
            return out

        if name == "netreg_open_learning_survey":
            final_url, body = cli.get("wap_00/wap_000600.asp")
            source = _extract_rel_path(cli.base, final_url, "wap_00/wap_000600.asp")
            form_parsed = parse_learning_survey_form(body)
            is_done, done_msg = detect_learning_survey_done(body, form_parsed)
            if is_done:
                return {
                    "ok": False,
                    "error": "already_done",
                    "message": done_msg or "一年級學習成效問卷已填寫完成。",
                    "source": source,
                }
            if not form_parsed["questions"]:
                return _layout_changed(source, "找不到一年級學習成效問卷題目，頁面可能已改版或非開放期間。")
            req_count = sum(1 for q in form_parsed["questions"] if q.get("required"))
            return _ok(
                {
                    "title": form_parsed["title"],
                    "year": form_parsed["year"],
                    "term": form_parsed["term"],
                    "status": form_parsed["status"],
                    "question_count": len(form_parsed["questions"]),
                    "required_count": req_count,
                    "questions": form_parsed["questions"],
                },
                source,
            )

        if name == "netreg_prepare_learning_survey":
            if "answers" not in args or not isinstance(args.get("answers"), dict):
                return {"ok": False, "error": "invalid_answers", "message": "必須提供 answers 物件。"}
            final_url, body = cli.get("wap_00/wap_000600.asp")
            source = _extract_rel_path(cli.base, final_url, "wap_00/wap_000600.asp")
            form_parsed = parse_learning_survey_form(body)
            is_done, done_msg = detect_learning_survey_done(body, form_parsed)
            if is_done:
                return {
                    "ok": False,
                    "error": "already_done",
                    "message": done_msg or "一年級學習成效問卷已填寫完成。",
                    "source": source,
                }
            if not form_parsed["questions"]:
                return _layout_changed(source, "找不到一年級學習成效問卷題目，頁面可能已改版或非開放期間。")

            form_action = _resolve_form_action(source, form_parsed.get("form_action", ""))
            if form_action.lower() not in WRITE_POST_ALLOWLIST:
                return _layout_changed(source, f"學習成效問卷表單送出目標異常：{form_action}")

            built = _build_survey_submission(
                form_parsed,
                args["answers"],
                check_required=True,
                mirror_cont_no=True,
            )
            post_fields = built["post_fields"]
            answered_lines = built["answered_lines"]
            unanswered = built["unanswered"]

            page_state = {
                "done": False,
                "hidden_fields": form_parsed["hidden_fields"],
                "submit_button": form_parsed["submit_button"],
                "questions": _canonical_questions_for_hash(form_parsed["questions"]),
            }
            snap_hash = compute_snapshot_hash(form_action, post_fields, page_state)

            summary_parts = [
                f"即將送出一年級學習成效問卷：{form_parsed['title'] or '一年級學習成效問卷'}（{form_parsed['year']} 學年第 {form_parsed['term']} 學期）。",
                "後果與撤回：送出後將正式紀錄一年級學習成效問卷，可能無法修改或重複填寫（irreversible: true）。",
                f"已填題目（共 {len(answered_lines)} 題）：",
            ]
            summary_parts.extend(f"- {ln}" for ln in answered_lines)
            if unanswered:
                summary_parts.append(f"未填寫選填題目（共 {len(unanswered)} 題）：")
                summary_parts.extend(f"- [{u['field']}] {u['question']}" for u in unanswered)
            else:
                summary_parts.append("未填寫題目：無（全數已填）。")
            summary = "\n".join(summary_parts)

            rec = st.create(
                action="learning_survey",
                key_field="survey_type",
                key_value="learning_survey",
                snapshot_hash=snap_hash,
                form_action=form_action,
                fields=post_fields,
                summary=summary,
                irreversible=True,
            )
            return {
                "ok": True,
                "confirm_id": rec.confirm_id,
                "action": "learning_survey",
                "title": form_parsed["title"],
                "year": form_parsed["year"],
                "term": form_parsed["term"],
                "irreversible": True,
                "answered_count": len(answered_lines),
                "unanswered_count": len(unanswered),
                "unanswered": unanswered,
                "summary": summary,
                "next_step": f'請向使用者確認上述填答內容後，呼叫 netreg_submit_learning_survey(confirm_id="{rec.confirm_id}") 送出。',
                "source": source,
            }

        if name == "netreg_submit_learning_survey":
            confirm_id = str(args.get("confirm_id") or "").strip()
            if not confirm_id:
                return {"ok": False, "error": "invalid_param", "message": "必須提供 confirm_id。"}

            def _refetch_learning_snapshot() -> str:
                rec = st.peek(confirm_id)
                if rec is None:
                    return "__missing_confirm__"
                final_url, body = cli.get("wap_00/wap_000600.asp")
                source = _extract_rel_path(cli.base, final_url, "wap_00/wap_000600.asp")
                fresh_form = parse_learning_survey_form(body)
                is_done, _ = detect_learning_survey_done(body, fresh_form)
                if is_done:
                    return "__already_done__"
                if not fresh_form["questions"]:
                    return "__form_layout_changed__"
                fresh_action = _resolve_form_action(source, fresh_form.get("form_action", ""))
                fresh_state = {
                    "done": False,
                    "hidden_fields": fresh_form["hidden_fields"],
                    "submit_button": fresh_form["submit_button"],
                    "questions": _canonical_questions_for_hash(fresh_form["questions"]),
                }
                return compute_snapshot_hash(fresh_action, rec.fields, fresh_state)

            def _verify_learning_submitted(_resp_html: str) -> tuple:
                _, body = cli.get("wap_00/wap_000600.asp")
                fresh_form = parse_learning_survey_form(body)
                is_done, done_msg = detect_learning_survey_done(body, fresh_form)
                if is_done:
                    return True, f"已確認一年級學習成效問卷完成送出：{done_msg}"
                return False, "重新讀取 wap_00/wap_000600.asp 後仍未呈現已填寫或無法再填狀態。"

            out = execute_two_phase_submit(
                cli,
                st,
                confirm_id,
                "learning_survey",
                "learning_survey",
                refetch_snapshot_fn=_refetch_learning_snapshot,
                verify_result_fn=_verify_learning_submitted,
                encoding="cp950",
            )
            out.setdefault("source", "wap_00/wap_000601.asp")
            return out

        raise NetregError("unknown_tool", f"未知工具：{name}")

    except NetregError as exc:
        out = {"ok": False, "error": exc.code, "message": cli.sanitize(exc.message)}
        out.update(exc.extra)
        return out


def call_tool(name: str, args: dict) -> str:
    res = dispatch_tool(name, args)
    return json.dumps(res, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- JSON-RPC

def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg: dict):
    method = msg.get("method")
    mid = msg.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method in ("notifications/initialized", "initialized"):
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            text = call_tool(name, args)
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except NetregError as exc:
            cli = get_default_client()
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"content": [{"type": "text", "text": cli.sanitize(exc.message)}], "isError": True},
            }
        except Exception as exc:
            cli = get_default_client()
            safe = cli.sanitize(f"內部錯誤：{type(exc).__name__}: {exc}")
            log(f"tool {name} 異常: {safe}")
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {"content": [{"type": "text", "text": safe}], "isError": True},
            }

    if mid is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> None:
    log(f"啟動 {SERVER_NAME} v{SERVER_VERSION}")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            log(f"無法解析輸入: {line[:200]}")
            continue
        if isinstance(msg, list):
            for m in msg:
                resp = handle(m)
                if resp:
                    send(resp)
        else:
            resp = handle(msg)
            if resp:
                send(resp)


if __name__ == "__main__":
    main()
