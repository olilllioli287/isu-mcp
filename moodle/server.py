#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Moodle MCP Server (zero-dependency, stdio JSON-RPC 2.0)

Wraps the Moodle Web Service REST API as MCP tools, so an agent can read
courses, deadlines and course files without launching a browser.

Config: config.json next to this file
        {"url": "https://moodle.sfu.edu.hk", "token": "<wstoken>"}
        The MOODLE_URL / MOODLE_TOKEN environment variables override it.

Note: stdout carries JSON-RPC frames only; every log line goes to stderr.
"""

import sys
import os
import json
import time
import ssl
import datetime
import re
import html
import hashlib
import mimetypes
import secrets
import shutil
import tempfile
import unicodedata
import uuid
import urllib.request
import urllib.parse

try:  # optional: browser-fingerprint HTTP client, required behind Cloudflare/WAF
    from curl_cffi import requests as _cf_requests
except Exception:  # pragma: no cover - stdlib fallback keeps the server zero-dependency
    _cf_requests = None

IMPERSONATE = "chrome"

_cf_session = None


def cf_client(fresh=False):
    """Shared curl_cffi session: browser TLS fingerprint plus cookies.

    A fresh session per request gets challenged by Cloudflare, so the session
    (and its cf_clearance cookie) must be reused across calls.
    """
    global _cf_session
    if _cf_requests is None:
        return None
    if fresh and _cf_session is not None:
        try:
            _cf_session.close()
        except Exception:
            pass
        _cf_session = None
    if _cf_session is None:
        _cf_session = _cf_requests.Session(impersonate=IMPERSONATE)
    return _cf_session

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "moodle-mcp"
SERVER_VERSION = "1.5.0"


def log(msg):
    sys.stderr.write("[moodle-mcp] %s\n" % msg)
    sys.stderr.flush()


class MoodleError(Exception):
    pass


CALL_DELAY_SECONDS = 0.15
BULK_STATUS_SIZE = 50  # sub-calls packed into one request


# ---------------------------------------------------------------- Config

def load_config():
    cfg = {
        "url": "",
        "token": "",
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                disk = json.load(f)
            for k in ("url", "token"):
                if disk.get(k):
                    cfg[k] = str(disk[k]).strip()
        except Exception as exc:
            log("config.json 读取失败: %s" % exc)
    env_url = os.environ.get("MOODLE_URL", "").strip()
    env_token = os.environ.get("MOODLE_TOKEN", "").strip()
    if env_url:
        cfg["url"] = env_url
    if env_token:
        cfg["token"] = env_token
    return cfg


PLACEHOLDER_TOKENS = ("", "<wstoken>", "wstoken", "your-token", "YOUR_TOKEN", "none", "null")

SETUP_GUIDE = """MOODLE ACCESS TOKEN — SETUP GUIDE
1) Sign in to your Moodle site in a browser.
2) Top-right avatar -> Preferences.
3) Account -> Security -> Manage access keys.
4) Click Create, choose the service "Moodle mobile web service", then confirm.
5) Copy the generated token (32 characters) right away - it is shown only once.
Note: SSO / OIDC-only accounts must use this Web UI route; get_token.py returns
invalidlogin for accounts that have no local password.
Then write config.json next to server.py:
    {"url": "https://your-moodle.example.com", "token": "<wstoken>"}
Or set the environment variables MOODLE_URL / MOODLE_TOKEN.
Finally restart the MCP server and call moodle_config_status to verify.

--- 中文 ---

MOODLE 访问令牌 — 配置引导
1) 浏览器登录你的 Moodle 站点。
2) 点击右上角头像 -> 偏好设定（Preferences）。
3) 账号 -> 安全性（Security）-> 管理存取金钥（Manage access keys）。
4) 点「建立 / Create」，服务选「Moodle mobile web service」，确认新增。
5) 立即复制生成的 token（32 位），该值只显示一次。
注意：纯 SSO / OIDC 账号必须走上述网页方式；没有本地密码的账号用 get_token.py
会返回 invalidlogin。
然后在 server.py 同目录写入 config.json：
    {"url": "https://your-moodle.example.com", "token": "<wstoken>"}
或设置环境变量 MOODLE_URL / MOODLE_TOKEN。
最后重启 MCP 服务，并调用 moodle_config_status 自检。"""


def mask_token(token):
    if not token:
        return "（空）"
    if len(token) <= 6:
        return token[:1] + "****"
    return token[:4] + "*" * (len(token) - 4)


def token_is_missing(token):
    return (token or "").strip().lower() in PLACEHOLDER_TOKENS


def config_report():
    url_env = os.environ.get("MOODLE_URL", "").strip()
    token_env = os.environ.get("MOODLE_TOKEN", "").strip()
    exists = os.path.exists(CONFIG_PATH)
    parsed = False
    parse_error = ""
    disk_url = ""
    disk_token = ""
    if exists:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                disk = json.load(f)
            parsed = True
            disk_url = str(disk.get("url") or "").strip()
            disk_token = str(disk.get("token") or "").strip()
        except Exception as exc:
            parse_error = str(exc)

    cfg = load_config()
    url = (cfg.get("url") or "").strip()
    if url_env:
        url_source = "环境变量 MOODLE_URL"
    elif disk_url:
        url_source = "config.json"
    else:
        url_source = "未配置"
    token = (cfg.get("token") or "").strip()
    if token_env and not token_is_missing(token_env):
        source = "环境变量 MOODLE_TOKEN"
    elif disk_token and not token_is_missing(disk_token):
        source = "config.json"
    elif token:
        source = "已配置但为占位符"
    else:
        source = "未配置"

    lines = [
        "Moodle MCP 配置自检 / Configuration self-check",
        "",
        "配置文件路径: %s" % CONFIG_PATH,
        "配置文件存在: %s" % ("是" if exists else "否"),
        "配置文件可解析: %s%s" % ("是" if parsed else "否", ("（错误：%s）" % parse_error) if parse_error else ""),
        "环境变量 MOODLE_URL: %s" % ("已设置" if url_env else "未设置"),
        "环境变量 MOODLE_TOKEN: %s" % ("已设置" if token_env else "未设置"),
        "生效 URL: %s" % (url or "（空）"),
        "URL 来源: %s" % url_source,
        "Token 来源: %s" % source,
        "Token 是否占位符: %s" % ("是" if token_is_missing(token) else "否"),
        "Token 长度: %d%s" % (len(token), "" if len(token) == 32 else "（异常，Moodle wstoken 通常为 32 位）"),
        "Token 预览: %s" % mask_token(token),
        "",
    ]
    if not url:
        lines.append("结论: 尚未配置 MOODLE_URL，请设置环境变量 MOODLE_URL 或在 config.json 填入 url。")
        lines.append("Result: MOODLE_URL is not configured.")
    elif token_is_missing(token):
        lines.append("结论: 尚未配置可用 Token。请调用 moodle_setup_guide 获取分步引导并转述给用户。")
        lines.append("Result: no usable token. Call moodle_setup_guide and walk the user through it.")
    else:
        lines.append("结论: Token 已配置，可调用 moodle_site_info 验证其有效性。")
        lines.append("Result: token present. Call moodle_site_info to confirm it is valid.")
    return "\n".join(lines)


# ---------------------------------------------------------------- HTTP

def moodle_call(function, params=None, cfg=None):
    cfg = cfg or load_config()
    base_url = (cfg.get("url") or "").strip()
    if not base_url:
        raise MoodleError("未設定 MOODLE_URL，請設定環境變數 MOODLE_URL 或在 config.json 填入 url。")
    token = cfg.get("token") or ""
    if not token:
        raise MoodleError(
            "[TOKEN_MISSING] error_code=TOKEN_MISSING next_tool=moodle_setup_guide\n"
            "未配置 Token。请编辑 %s 写入 {\"url\":\"...\",\"token\":\"<wstoken>\"}，"
            "或设置环境变量 MOODLE_TOKEN。获取方式见 README。\n"
            "Agent 请立即调用 moodle_setup_guide 获取引导并逐步转述给用户，"
            "配置完成后调用 moodle_config_status 自检。" % CONFIG_PATH
        )
    endpoint = base_url.rstrip("/") + "/webservice/rest/server.php"

    pairs = [
        ("wstoken", token),
        ("wsfunction", function),
        ("moodlewsrestformat", "json"),
    ]
    for key, val in (params or {}).items():
        if val is None:
            continue
        if isinstance(val, (list, tuple)):
            if not val:
                continue
            for i, item in enumerate(val):
                if isinstance(item, dict):
                    for k2, v2 in item.items():
                        pairs.append(("%s[%d][%s]" % (key, i, k2), str(v2)))
                else:
                    pairs.append(("%s[%d]" % (key, i), str(item)))
        elif isinstance(val, dict):
            for k2, v2 in val.items():
                pairs.append(("%s[%s]" % (key, k2), str(v2)))
        elif isinstance(val, bool):
            pairs.append((key, "1" if val else "0"))
        else:
            pairs.append((key, str(val)))

    body = urllib.parse.urlencode(pairs).encode("utf-8")
    if _cf_requests is not None:
        err = None
        for attempt in (0, 1):
            try:
                sess = cf_client(fresh=(attempt == 1))
                resp = sess.post(
                    endpoint,
                    data=body,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    timeout=45,
                )
                if resp.status_code >= 400:
                    err = MoodleError("HTTP %s: %s" % (resp.status_code, (resp.reason or "Forbidden")))
                    if resp.status_code in (403, 429):
                        continue
                    raise err
                raw = resp.text
                err = None
                break
            except MoodleError:
                raise
            except Exception as exc:
                err = MoodleError("网络请求失败: %s" % exc)
                if attempt == 1:
                    break
        if err is not None:
            raise err
    else:
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "MoodleMCP/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=40, context=ssl.create_default_context()) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise MoodleError("HTTP %s: %s" % (exc.code, exc.reason))
        except Exception as exc:
            raise MoodleError("网络请求失败: %s" % exc)

    if CALL_DELAY_SECONDS > 0:
        time.sleep(CALL_DELAY_SECONDS)

    raw = raw.strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        raise MoodleError("响应非 JSON，可能是登录页或防火墙拦截: %s" % raw[:300])

    if isinstance(data, dict) and (data.get("exception") or data.get("errorcode")):
        raise MoodleError("%s: %s" % (data.get("errorcode", "error"), data.get("message", "")))
    return data


# ---------------------------------------------------------------- Links and weeks

def with_token(url, cfg=None):
    """Append the token to a pluginfile URL so a script can fetch it directly."""
    if not url:
        return url
    if "token=" in url:
        return url
    cfg = cfg or load_config()
    tok = (cfg.get("token") or "").strip()
    if not tok:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + "token=" + urllib.parse.quote(tok)


def normalize_week(value):
    """Coerce 6 / '6' / 'Week 6' to an int; the all keyword stays 'all'."""
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in ("all", "*", "全部", "所有"):
        return "all"
    m = re.search(r"\d+", s)
    return int(m.group(0)) if m else None


def section_week(name):
    """Read the week number from a section name, or None when unnumbered.

    Understands "Week 6", "Unit 4", "第 6 周 / 第 6 週" and number-prefixed
    topics such as "6. Sorting" or "6) Sorting". Overview blocks ("General",
    "Project Submission", "Online Judge Questions") carry no number and
    therefore return None: they can never share a slot with a real week, so a
    topic titled after its own index is never mistaken for a positional week.
    """
    s = str(name or "")
    for pat in (r"week\s*0*(\d+)", r"(?:unit|lesson|chapter|topic)\s*0*(\d+)",
                r"第\s*0*(\d+)\s*[周週]"):
        m = re.search(pat, s, re.I)
        if m:
            return int(m.group(1))
    m = re.search(r"^\s*0*(\d+)\s*[\.\)、:：]\s*\S", s)
    if m:
        return int(m.group(1))
    return None


def section_label(week, name):
    """Folder name for a section: Week N when numbered, its own title otherwise."""
    if week is not None:
        return "Week %s" % week
    safe = re.sub(r'[\\/:*?"<>|]+', " ", str(name or "")).strip()
    return safe or "Unsorted"


def assign_attachments(course_id, cfg=None):
    """Assignment brief attachments keyed by assign id: {assign_id: [file...]}."""
    try:
        raw = moodle_call("mod_assign_get_assignments", {"courseids": [int(course_id)]}, cfg=cfg)
    except MoodleError as exc:
        log("作业附件查询失败: %s" % exc)
        return {}
    out = {}
    for course in (raw.get("courses") or []):
        for a in (course.get("assignments") or []):
            files = []
            seen = set()
            for key in ("introattachments", "introfiles"):
                for f in (a.get(key) or []):
                    fn = f.get("filename")
                    if not fn or fn in seen:
                        continue
                    seen.add(fn)
                    files.append({
                        "filename": fn,
                        "filesize": f.get("filesize"),
                        "modified": ts2s(f.get("timemodified")),
                        "url": f.get("fileurl"),
                    })
            if files:
                out[a.get("id")] = files
    return out


def week_manifest(course_id, week, cfg=None):
    """Collect the downloadable files of one week, or of every week."""
    cid = int(course_id)
    data = moodle_call("core_course_get_contents", {"courseid": cid}, cfg=cfg)
    att = assign_attachments(cid, cfg=cfg)
    wanted = normalize_week(week)
    result = []
    for sec in (data or []):
        sec_name = sec.get("name") or ("Section %s" % sec.get("section"))
        w = section_week(sec_name)
        if wanted != "all" and w != wanted:
            continue
        files = []
        for mod in (sec.get("modules") or []):
            for cnt in (mod.get("contents") or []):
                if cnt.get("type") == "file" and cnt.get("fileurl"):
                    files.append({
                        "filename": cnt.get("filename") or "unnamed.bin",
                        "filesize": cnt.get("filesize"),
                        "modified": ts2s(cnt.get("timemodified")),
                        "url": with_token(cnt.get("fileurl"), cfg),
                        "from": mod.get("name"),
                    })
            if mod.get("modname") == "assign":
                for f in att.get(mod.get("instance"), []):
                    item = dict(f)
                    item["url"] = with_token(item.get("url"), cfg)
                    item["from"] = mod.get("name")
                    files.append(item)
        if not files and wanted == "all":
            continue
        result.append({"week": w, "label": section_label(w, sec_name),
                       "section": sec_name, "files": files})
    return result


def fetch_to_file(url, dest):
    """Download to dest and return (bytes written, content_type)."""
    tmp = dest + ".part"
    try:
        if _cf_requests is not None:
            try:
                sess = cf_client()
                resp = sess.get(url, timeout=180, stream=True)
                if resp.status_code in (403, 429):
                    try:
                        resp.close()
                    except Exception:
                        pass
                    sess = cf_client(fresh=True)
                    resp = sess.get(url, timeout=180, stream=True)
                try:
                    if resp.status_code >= 400:
                        raise MoodleError("下载失败: HTTP %s" % resp.status_code)
                    ctype = resp.headers.get("Content-Type") or ""
                    first = True
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_content(262144):
                            if not chunk:
                                continue
                            if first:
                                first = False
                                if chunk[:1] == b"{" and b'"error' in chunk[:200]:
                                    raise MoodleError(
                                        "下载被拒，站点返回：%s" % chunk[:200].decode("utf-8", "replace"))
                            fh.write(chunk)
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            except MoodleError:
                raise
            except Exception as exc:
                raise MoodleError("下载失败: %s" % exc)
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "MoodleMCP/1.1"})
            with urllib.request.urlopen(req, timeout=180, context=ssl.create_default_context()) as resp:
                ctype = resp.headers.get("Content-Type") or ""
                first = resp.read(65536)
                if first[:1] == b"{" and b'"error' in first[:200]:
                    raise MoodleError("下载被拒，站点返回：%s" % first[:200].decode("utf-8", "replace"))
                with open(tmp, "wb") as fh:
                    fh.write(first)
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        fh.write(chunk)
        os.replace(tmp, dest)
    except MoodleError:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
        raise
    return os.path.getsize(dest), ctype


# ---------------------------------------------------------------- Write HTTP helpers (no retry)

def sanitize_error(text, token=None):
    """Mask any token/wstoken query values or raw token occurrences from error messages."""
    s = str(text or "")
    s = re.sub(r"([?&](?:ws)?token=)[^&\s'\"\)\]]+", r"\1[REDACTED]", s, flags=re.I)
    s = re.sub(r"((?:ws)?token\s*[=:]\s*)[^\s&,'\"\)\]]+", r"\1[REDACTED]", s, flags=re.I)
    if token:
        tok = str(token).strip()
        if tok:
            s = s.replace(tok, "[REDACTED]")
            quoted = urllib.parse.quote(tok, safe="")
            if quoted and quoted != tok:
                s = s.replace(quoted, "[REDACTED]")
    return s


def _use_cf_for_url(url):
    if _cf_requests is None:
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return False
    except Exception:
        pass
    return True


def _encode_nested_params(params, prefix=""):
    """Recursively encode nested dicts/lists into Moodle PHP-style form pairs."""
    pairs = []
    if isinstance(params, dict):
        for key, val in params.items():
            if val is None:
                continue
            full_key = "%s[%s]" % (prefix, key) if prefix else str(key)
            if isinstance(val, (dict, list, tuple)):
                pairs.extend(_encode_nested_params(val, full_key))
            elif isinstance(val, bool):
                pairs.append((full_key, "1" if val else "0"))
            else:
                pairs.append((full_key, str(val)))
    elif isinstance(params, (list, tuple)):
        for i, item in enumerate(params):
            if item is None:
                continue
            full_key = "%s[%d]" % (prefix, i) if prefix else str(i)
            if isinstance(item, (dict, list, tuple)):
                pairs.extend(_encode_nested_params(item, full_key))
            elif isinstance(item, bool):
                pairs.append((full_key, "1" if item else "0"))
            else:
                pairs.append((full_key, str(item)))
    return pairs


def _extract_warnings(data):
    """Return list of warning dicts if Moodle response contains any warnings."""
    if isinstance(data, dict):
        w = data.get("warnings")
        if isinstance(w, list) and len(w) > 0:
            return w
    elif isinstance(data, list) and len(data) > 0:
        if all(isinstance(item, dict) for item in data):
            return data
    return []


def _require_moodle_url(cfg):
    base_url = (cfg.get("url") or "").strip()
    if not base_url:
        raise MoodleError("未設定 MOODLE_URL，請設定環境變數 MOODLE_URL 或在 config.json 填入 url。")
    return base_url


def _same_origin(url_a, url_b):
    """Return True iff url_a and url_b have the same scheme, host, and effective port."""
    try:
        pa = urllib.parse.urlparse(str(url_a or ""))
        pb = urllib.parse.urlparse(str(url_b or ""))
    except Exception:
        return False
    sa = (pa.scheme or "").lower()
    sb = (pb.scheme or "").lower()
    ha = (pa.hostname or "").lower()
    hb = (pb.hostname or "").lower()
    if not sa or not sb or not ha or not hb:
        return False
    if sa != sb or ha != hb:
        return False
    default_ports = {"http": 80, "https": 443}
    port_a = pa.port if pa.port is not None else default_ports.get(sa)
    port_b = pb.port if pb.port is not None else default_ports.get(sb)
    return port_a == port_b


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_moodle_json_error(chunk, content_type=""):
    """Detect whether downloaded bytes represent a Moodle JSON error object."""
    stripped = (chunk or b"").lstrip()
    if not stripped.startswith(b"{"):
        return False
    try:
        parsed = json.loads(stripped.decode("utf-8", "strict"))
        if isinstance(parsed, dict) and (
            parsed.get("exception")
            or parsed.get("errorcode")
            or ("error" in parsed and isinstance(parsed.get("error"), str))
        ):
            return True
    except Exception:
        # Partial first chunk of a larger JSON error payload
        head = stripped[:512]
        if (b'"exception"' in head or b'"errorcode"' in head or b'"error"' in head) and (
            "json" in (content_type or "").lower() or b'"message"' in head or b'"errorcode"' in head
        ):
            return True
    return False


def moodle_write_call(function, params=None, cfg=None):
    """Dedicated write REST helper: recursive nested params, strict warnings check, NO retries."""
    cfg = cfg or load_config()
    base_url = _require_moodle_url(cfg)
    token = (cfg.get("token") or "").strip()
    if token_is_missing(token):
        raise MoodleError("未設定有效的 MOODLE_TOKEN，無法執行寫入操作。")
    endpoint = base_url.rstrip("/") + "/webservice/rest/server.php"

    pairs = [
        ("wstoken", token),
        ("wsfunction", function),
        ("moodlewsrestformat", "json"),
    ]
    pairs.extend(_encode_nested_params(params or {}))
    body = urllib.parse.urlencode(pairs).encode("utf-8")

    if _use_cf_for_url(endpoint):
        try:
            sess = cf_client()
            resp = sess.post(
                endpoint,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=45,
            )
            if resp.status_code >= 400:
                raise MoodleError(sanitize_error(
                    "寫入請求失敗 HTTP %s: %s" % (resp.status_code, resp.reason or "Error"), token
                ))
            raw = resp.text
        except MoodleError:
            raise
        except Exception as exc:
            raise MoodleError(sanitize_error("寫入網路請求失敗: %s" % exc, token))
    else:
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "MoodleMCP/1.0",
            },
        )
        ctx = ssl.create_default_context() if endpoint.lower().startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=45, context=ctx) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise MoodleError(sanitize_error("寫入請求失敗 HTTP %s: %s" % (exc.code, exc.reason), token))
        except Exception as exc:
            raise MoodleError(sanitize_error("寫入網路請求失敗: %s" % exc, token))

    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        raise MoodleError(sanitize_error("寫入回應非 JSON，可能是登入頁或防火牆攔截: %s" % raw[:300], token))

    if isinstance(data, dict) and (data.get("exception") or data.get("errorcode") or data.get("error")):
        code = data.get("errorcode") or data.get("exception") or "error"
        msg = data.get("message") or data.get("error") or ""
        raise MoodleError(sanitize_error("%s: %s" % (code, msg), token))

    warnings = _extract_warnings(data)
    if warnings:
        parts = []
        for w in warnings:
            code = w.get("warningcode") or "warning"
            msg = w.get("message") or str(w)
            parts.append("%s: %s" % (code, msg))
        raise MoodleError(sanitize_error("Moodle 回傳警告，寫入視為失敗：%s" % "; ".join(parts), token))

    return data


def _build_multipart_body(fields, file_field_name, filename, file_bytes):
    """Build multipart/form-data payload using stdlib only."""
    boundary = "----MoodleMCPBoundary" + uuid.uuid4().hex
    chunks = []
    for name, val in fields:
        chunks.append(("--%s\r\n" % boundary).encode("ascii"))
        chunks.append(('Content-Disposition: form-data; name="%s"\r\n\r\n' % name).encode("utf-8"))
        chunks.append(str(val).encode("utf-8"))
        chunks.append(b"\r\n")
    safe_fn = filename.replace("\\", "_").replace('"', "_")
    chunks.append(("--%s\r\n" % boundary).encode("ascii"))
    chunks.append((
        'Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
        % (file_field_name, safe_fn)
    ).encode("utf-8"))
    chunks.append(file_bytes)
    chunks.append(b"\r\n")
    chunks.append(("--%s--\r\n" % boundary).encode("ascii"))
    return b"".join(chunks), "multipart/form-data; boundary=%s" % boundary


def moodle_upload_file(local_path, filename, filepath="/", itemid=0, cfg=None):
    """Upload a single file to /webservice/upload.php draft area (uses `token` field, NO retries)."""
    cfg = cfg or load_config()
    base_url = _require_moodle_url(cfg)
    token = (cfg.get("token") or "").strip()
    if token_is_missing(token):
        raise MoodleError("未設定有效的 MOODLE_TOKEN，無法上傳檔案。")
    endpoint = base_url.rstrip("/") + "/webservice/upload.php"

    fp = (filepath or "/").strip()
    if not fp.startswith("/"):
        fp = "/" + fp
    if not fp.endswith("/"):
        fp = fp + "/"

    try:
        with open(local_path, "rb") as fh:
            file_bytes = fh.read()
    except Exception as exc:
        raise MoodleError(sanitize_error("讀取待上傳檔案失敗 (%s): %s" % (filename, exc), token))

    fields = [
        ("token", token),
        ("filearea", "draft"),
        ("itemid", str(int(itemid or 0))),
        ("filepath", fp),
    ]
    body, content_type = _build_multipart_body(fields, "file_1", filename, file_bytes)

    if _use_cf_for_url(endpoint):
        try:
            sess = cf_client()
            resp = sess.post(
                endpoint,
                data=body,
                headers={"Content-Type": content_type},
                timeout=120,
            )
            if resp.status_code >= 400:
                raise MoodleError(sanitize_error(
                    "檔案上傳失敗 (%s) HTTP %s: %s" % (filename, resp.status_code, resp.reason or "Error"), token
                ))
            raw = resp.text
        except MoodleError:
            raise
        except Exception as exc:
            raise MoodleError(sanitize_error("檔案上傳網路錯誤 (%s): %s" % (filename, exc), token))
    else:
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": content_type,
                "User-Agent": "MoodleMCP/1.0",
            },
        )
        ctx = ssl.create_default_context() if endpoint.lower().startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=120, context=ctx) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise MoodleError(sanitize_error(
                "檔案上傳失敗 (%s) HTTP %s: %s" % (filename, exc.code, exc.reason), token
            ))
        except Exception as exc:
            raise MoodleError(sanitize_error("檔案上傳網路錯誤 (%s): %s" % (filename, exc), token))

    raw = (raw or "").strip()
    try:
        data = json.loads(raw)
    except Exception:
        raise MoodleError(sanitize_error("上傳回應非 JSON (%s): %s" % (filename, raw[:300]), token))

    if isinstance(data, dict) and (data.get("error") or data.get("exception") or data.get("errorcode")):
        code = data.get("errorcode") or data.get("exception") or "upload_error"
        msg = data.get("error") or data.get("message") or ""
        raise MoodleError(sanitize_error("檔案上傳被拒 (%s) %s: %s" % (filename, code, msg), token))

    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise MoodleError(sanitize_error("上傳回應格式異常 (%s): %s" % (filename, str(data)[:200]), token))

    ret_itemid = data[0].get("itemid")
    if ret_itemid is None:
        raise MoodleError(sanitize_error("上傳回應缺少 itemid (%s)" % filename, token))
    return int(ret_itemid), data[0]


def download_existing_file(fileurl, dest_path, expected_size, cfg=None, filename=None):
    """Download an existing submission file with strict origin, HTTP 200, JSON-error, HTML, and size checks (NO retries)."""
    cfg = cfg or load_config()
    base_url = _require_moodle_url(cfg)
    token = (cfg.get("token") or "").strip()
    if not _same_origin(fileurl, base_url):
        raise MoodleError(sanitize_error(
            "舊檔下載網址與 MOODLE_URL 非同一網站（scheme 或 host 不同），拒絕附加權杖並中止下載。",
            token,
        ))
    url = with_token(fileurl, cfg=cfg)
    fname = filename or os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(fileurl).path))
    ext = os.path.splitext(str(fname or "").lower())[1]
    is_html_file = ext in (".html", ".htm")
    tmp = dest_path + ".part"
    try:
        written = 0
        if _use_cf_for_url(url):
            try:
                sess = cf_client()
                resp = sess.get(url, timeout=120, stream=True, allow_redirects=False)
                try:
                    if resp.status_code != 200:
                        raise MoodleError("舊檔下載失敗: 預期 HTTP 200，收到 HTTP %s" % resp.status_code)
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if (not is_html_file) and ("text/html" in ctype):
                        raise MoodleError("舊檔下載拿到 HTML 頁面（Content-Type=%s），疑似登入失效或權限錯誤" % ctype)
                    first = True
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_content(262144):
                            if not chunk:
                                continue
                            if first:
                                first = False
                                if _is_moodle_json_error(chunk, ctype):
                                    raise MoodleError("舊檔下載收到 JSON 錯誤：%s" % chunk[:200].decode("utf-8", "replace"))
                            fh.write(chunk)
                            written += len(chunk)
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            except MoodleError:
                raise
            except Exception as exc:
                raise MoodleError("舊檔下載網路失敗: %s" % exc)
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "MoodleMCP/1.1"})
            handlers = [_NoRedirectHandler()]
            if url.lower().startswith("https://"):
                handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
            opener = urllib.request.build_opener(*handlers)
            try:
                with opener.open(req, timeout=120) as resp:
                    status_code = getattr(resp, "status", None)
                    if status_code is None:
                        status_code = resp.getcode()
                    if status_code != 200:
                        raise MoodleError("舊檔下載失敗: 預期 HTTP 200，收到 HTTP %s" % status_code)
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if (not is_html_file) and ("text/html" in ctype):
                        raise MoodleError("舊檔下載拿到 HTML 頁面（Content-Type=%s），疑似登入失效或權限錯誤" % ctype)
                    first_chunk = resp.read(65536)
                    if _is_moodle_json_error(first_chunk, ctype):
                        raise MoodleError("舊檔下載收到 JSON 錯誤：%s" % first_chunk[:200].decode("utf-8", "replace"))
                    with open(tmp, "wb") as fh:
                        if first_chunk:
                            fh.write(first_chunk)
                            written += len(first_chunk)
                        while True:
                            chunk = resp.read(262144)
                            if not chunk:
                                break
                            fh.write(chunk)
                            written += len(chunk)
            except urllib.error.HTTPError as exc:
                raise MoodleError("舊檔下載失敗: HTTP %s %s" % (exc.code, exc.reason))
            except MoodleError:
                raise
            except Exception as exc:
                raise MoodleError("舊檔下載網路失敗: %s" % exc)

        if expected_size is not None and written != int(expected_size):
            raise MoodleError("舊檔大小不符：預期 %s bytes，實際下載 %s bytes" % (expected_size, written))

        os.replace(tmp, dest_path)
        return written
    except Exception as exc:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
        if isinstance(exc, MoodleError):
            raise MoodleError(sanitize_error(str(exc), token))
        raise MoodleError(sanitize_error("舊檔下載異常: %s" % exc, token))


# ---------------------------------------------------------------- Tool functions

def ts2s(epoch):
    if not epoch:
        return "未设置"
    try:
        return datetime.datetime.fromtimestamp(int(epoch)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(epoch)


def now_epoch():
    return int(time.time())


def get_site_info(cfg=None):
    return moodle_call("core_webservice_get_site_info", cfg=cfg)


def list_courses(cfg=None):
    info = get_site_info(cfg=cfg)
    userid = info.get("userid")
    courses = moodle_call("core_enrol_get_users_courses", {"userid": userid}, cfg=cfg)
    out = []
    for c in courses or []:
        out.append({
            "id": c.get("id"),
            "shortname": c.get("shortname"),
            "fullname": c.get("fullname"),
            "visible": c.get("visible"),
            "enddate": ts2s(c.get("enddate")) if c.get("enddate") else None,
        })
    return {"userid": userid, "username": info.get("username"), "courses": out}


def collect_assignments(cfg=None, courseids=None):
    if courseids is None:
        courseids = [c["id"] for c in list_courses(cfg=cfg)["courses"]]
    if not courseids:
        return []
    raw = moodle_call("mod_assign_get_assignments", {"courseids": courseids}, cfg=cfg)
    result = []
    for course in (raw.get("courses") or []):
        for a in (course.get("assignments") or []):
            result.append({
                "course_id": course.get("id"),
                "course": course.get("fullname") or course.get("shortname"),
                "assign_id": a.get("id"),
                "cmid": a.get("cmid"),
                "name": a.get("name"),
                "duedate": a.get("duedate") or 0,
                "cutoffdate": a.get("cutoffdate") or 0,
                "allowsubmissionsfromdate": a.get("allowsubmissionsfromdate") or 0,
                "intro": (a.get("intro") or "")[:200],
            })
    return result


def submission_state(assign_id, cfg=None):
    try:
        st = moodle_call("mod_assign_get_submission_status", {"assignid": assign_id}, cfg=cfg)
    except MoodleError as exc:
        return ("unknown(%s)" % str(exc).split(":")[0], 0, None)
    return _parse_submission_state(st)


def submission_states(assign_ids, cfg=None):
    """Read-only bulk submission_state: {assign_id: (status, timemodified, graded)}.

    Packs many mod_assign_get_submission_status calls into one HTTP request.
    Whatever the bulk call cannot answer falls back to submission_state().
    """
    ids = list(dict.fromkeys(assign_ids))
    out = {}
    pos = 0
    while pos < len(ids):
        chunk = ids[pos:pos + BULK_STATUS_SIZE]
        try:
            raw = moodle_call("tool_mobile_call_external_functions", {"requests": [
                {"function": "mod_assign_get_submission_status",
                 "arguments": json.dumps({"assignid": a})} for a in chunk]}, cfg=cfg)
        except MoodleError as exc:
            log("bulk status unavailable, falling back: %s" % str(exc).split(":")[0])
            break
        responses = (raw.get("responses") if isinstance(raw, dict) else None) or []
        if not responses:
            break
        # Answers come back in request order; Moodle stops after the first
        # failing sub-call, so resume right after the last answer we got.
        for assign_id, item in zip(chunk, responses):
            if item.get("error"):
                continue
            try:
                st = json.loads(item.get("data") or "")
            except ValueError:
                continue
            if isinstance(st, dict):
                out[assign_id] = _parse_submission_state(st)
        pos += min(len(responses), len(chunk))
    for assign_id in ids:
        if assign_id not in out:
            out[assign_id] = submission_state(assign_id, cfg=cfg)
    return out


def _parse_submission_state(st):
    last = st.get("lastattempt") or {}
    sub = last.get("submission") or {}
    status = sub.get("status") or "new"
    graded = bool((last.get("gradingstatus") or "").lower().startswith("graded"))
    return (status, sub.get("timemodified") or 0, graded)


def detailed_submission_state(assign_id, cfg=None):
    """Fetch detailed submission status (teamsubmission, canedit, locked, cansubmit, etc.)."""
    cfg = cfg or load_config()
    token = (cfg.get("token") or "").strip()
    try:
        st = moodle_call("mod_assign_get_submission_status", {"assignid": assign_id}, cfg=cfg)
    except MoodleError as exc:
        raise MoodleError(sanitize_error(str(exc), token))
    last = st.get("lastattempt") or {}
    has_team_sub = bool(last.get("teamsubmission"))
    sub = last.get("teamsubmission") or last.get("submission") or {}
    files, online_text, online_format = _extract_submission_content(sub)
    gradingstatus = str(last.get("gradingstatus") or "")
    return {
        "raw": st,
        "lastattempt": last,
        "submission": sub,
        "has_team_sub": has_team_sub,
        "status": str(sub.get("status") or "new"),
        "timemodified": int(sub.get("timemodified") or 0),
        "canedit": bool(last.get("canedit")),
        "locked": bool(last.get("locked")),
        "cansubmit": bool(last.get("cansubmit")),
        "submissionsenabled": bool(last.get("submissionsenabled", True)),
        "gradingstatus": gradingstatus,
        "graded": gradingstatus.lower().startswith("graded"),
        "extensionduedate": int(last.get("extensionduedate") or 0),
        "files": files,
        "online_text": online_text,
        "online_format": online_format,
    }


def quiz_report(cfg=None, courseids=None):
    """Quiz attempt state per quiz: submitted / in_progress / not_attempted.

    Unlike turnitintooltwo, quizzes do expose per-user attempts through
    mod_quiz_get_user_attempts, so a quiz is no longer a blind spot: an empty
    attempt list means never opened, a finished attempt means handed in.
    """
    courses = list_courses(cfg=cfg)
    if courseids is None:
        courseids = [c["id"] for c in courses["courses"]]
    names = {c["id"]: (c["shortname"] or c["fullname"]) for c in courses["courses"]}
    userid = courses.get("userid") or get_site_info(cfg=cfg).get("userid")
    now = now_epoch()
    rows = []
    for cid in courseids:
        try:
            data = moodle_call("mod_quiz_get_quizzes_by_courses", {"courseids": [int(cid)]}, cfg=cfg)
        except MoodleError as exc:
            log("测验清单查询跳过课程 %s: %s" % (cid, exc))
            continue
        for q in (data.get("quizzes") or []):
            qid = q.get("id")
            row = {
                "course": names.get(cid) or cid,
                "course_id": cid,
                "quiz_id": qid,
                "name": q.get("name"),
                "max_grade": q.get("grade"),
                "opens_at": ts2s(q.get("timeopen")) if q.get("timeopen") else None,
                "closes_at": ts2s(q.get("timeclose")) if q.get("timeclose") else None,
                "time_limit_min": int((q.get("timelimit") or 0) // 60) or None,
                "attempts_allowed": q.get("attempts"),
            }
            try:
                att = moodle_call("mod_quiz_get_user_attempts",
                                  {"quizid": qid, "userid": userid, "status": "all"}, cfg=cfg)
            except MoodleError as exc:
                row.update({"state": "unverifiable", "detail": str(exc)[:120],
                            "attempts": None, "best_grade": None, "finished_at": None})
                rows.append(row)
                continue
            attempts = att.get("attempts") or []
            finished = [a for a in attempts if (a.get("state") or "") == "finished"]
            running = [a for a in attempts if (a.get("state") or "") in ("inprogress", "overdue")]
            if finished:
                state = "submitted"
            elif running:
                state = "in_progress"
            elif attempts:
                state = "attempt_abandoned"
            else:
                state = "not_attempted"
            best = max([a.get("sumgrades") or 0 for a in finished], default=None)
            row.update({
                "state": state,
                "attempts": len(attempts),
                "best_grade": best,
                "finished_at": ts2s(max([a.get("timefinish") or 0 for a in finished], default=0)) if finished else None,
            })
            close_ts = q.get("timeclose") or 0
            row["expired"] = bool(close_ts and close_ts < now and state != "submitted")
            rows.append(row)
    return rows


def recent_updates(cfg=None, days=7, courseids=None, include_announcements=True):
    courses = list_courses(cfg=cfg)
    if courseids is None:
        courseids = [c["id"] for c in courses["courses"]]
    since = now_epoch() - int(days) * 86400
    rows = []
    for cid in courseids:
        try:
            data = moodle_call("core_course_get_updates_since", {"courseid": cid, "since": since}, cfg=cfg)
        except MoodleError as exc:
            log("更新查询跳过课程 %s: %s" % (cid, exc))
            continue
        for u in (data.get("instances") or []):
            for upd in (u.get("updates") or []):
                rows.append({
                    "course_id": cid,
                    "component": u.get("contextlevel") and u.get("name") or u.get("name"),
                    "name": upd.get("name"),
                    "timeupdated": upd.get("timeupdated"),
                    "itemurl": upd.get("url"),
                })
    if include_announcements:
        # core_course_get_updates_since 看不到老師發在「公告」論壇的貼文，另外補進來。
        try:
            for a in announcements(cfg=cfg, courseids=courseids, limit=10, since=since):
                rows.append({
                    "course_id": a["course_id"],
                    "component": "announcement",
                    "name": a["title"],
                    "timeupdated": a["timemodified"],
                    "itemurl": a.get("url"),
                    "preview": a["message"][:200],
                })
        except MoodleError as exc:
            log("公告查询失败: %s" % exc)
    rows.sort(key=lambda r: r.get("timeupdated") or 0, reverse=True)
    for r in rows:
        r["time_text"] = ts2s(r.get("timeupdated"))
    return rows


def _strip_html(text):
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", text or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def announcements(cfg=None, courseids=None, limit=5, since=None):
    """課程公告（type=news 的論壇）：每門課取最新 limit 則，內文已去 HTML；since 為 epoch 秒，只留較新的。"""
    cfg = cfg or load_config()
    limit = max(1, min(int(limit), 50))
    courses = list_courses(cfg=cfg)
    name_map = {c["id"]: c["fullname"] for c in courses["courses"]}
    if courseids is None:
        courseids = list(name_map)
    base = (cfg.get("url") or "").rstrip("/")
    rows = []
    for cid in courseids:
        try:
            forums = moodle_call("mod_forum_get_forums_by_courses", {"courseids": [cid]}, cfg=cfg)
        except MoodleError as exc:
            log("公告论坛查询跳过课程 %s: %s" % (cid, exc))
            continue
        course_rows = []
        for f in (forums if isinstance(forums, list) else []):
            if f.get("type") != "news":
                continue
            try:
                data = moodle_call("mod_forum_get_forum_discussions", {"forumid": f.get("id"), "perpage": limit}, cfg=cfg)
            except MoodleError as exc:
                log("公告讨论查询跳过课程 %s 论坛 %s: %s" % (cid, f.get("id"), exc))
                continue
            for d in ((data or {}).get("discussions") or []):
                t = d.get("timemodified") or d.get("created") or 0
                if since and t < since:
                    continue
                course_rows.append({
                    "course_id": cid,
                    "course_name": name_map.get(cid, str(cid)),
                    "forum_id": f.get("id"),
                    "discussion_id": d.get("discussion"),
                    "title": html.unescape(d.get("name") or d.get("subject") or ""),
                    "author": d.get("userfullname"),
                    "timemodified": t,
                    "time_text": ts2s(t),
                    "pinned": bool(d.get("pinned")),
                    "message": _strip_html(d.get("message")),
                    "url": "%s/mod/forum/discuss.php?d=%s" % (base, d.get("discussion")) if d.get("discussion") else None,
                })
        course_rows.sort(key=lambda r: r["timemodified"], reverse=True)
        rows.extend(course_rows[:limit])
    rows.sort(key=lambda r: r["timemodified"], reverse=True)
    return rows


def pending_report(cfg=None, ahead_days=14, courseids=None):
    courses = list_courses(cfg=cfg)
    names = {c["id"]: c["fullname"] for c in courses["courses"]}
    assigns = collect_assignments(cfg=cfg, courseids=courseids)
    now = now_epoch()
    horizon = now + int(ahead_days) * 86400
    items = []
    states = submission_states([a["assign_id"] for a in assigns], cfg=cfg)
    for a in assigns:
        status, modified, graded = states[a["assign_id"]]
        a["status"] = status
        a["graded"] = graded
        a["submitted"] = status == "submitted"
        a["course_name"] = names.get(a["course_id"]) or a["course"]
        due = a["duedate"]
        a["due_text"] = ts2s(due)
        if not a["submitted"]:
            if due and due < now:
                a["bucket"] = "overdue"
                a["days_left"] = int((due - now) // 86400)
            elif due and due <= horizon:
                a["bucket"] = "due_soon"
                a["days_left"] = int((due - now) // 86400)
            else:
                a["bucket"] = "open"
                a["days_left"] = None
        else:
            a["bucket"] = "done"
            a["days_left"] = None
        items.append(a)
    return items


# ---------------------------------------------------------------- Rendering

def render_digest(days=7, ahead_days=14, cfg=None):
    lines = []
    info = get_site_info(cfg=cfg)
    courses = list_courses(cfg=cfg)
    cids = [c["id"] for c in courses["courses"]]

    lines.append("# Moodle 课业简报")
    lines.append("")
    lines.append("- 站点：%s" % info.get("sitename"))
    lines.append("- 账号：%s" % info.get("username"))
    lines.append("- 生成时间：%s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    lines.append("- 课程数：%d" % len(cids))
    lines.append("")

    # 1. Recent additions
    lines.append("## 一、近 %d 天新增内容" % days)
    lines.append("")
    try:
        ups = recent_updates(cfg=cfg, days=days, courseids=cids, include_announcements=False)
    except MoodleError as exc:
        ups = []
        lines.append("> 取更新失败：%s" % exc)
        lines.append("")
    if ups:
        lines.append("| 课程 | 项目 | 更新时间 |")
        lines.append("|---|---|---|")
        name_map = {c["id"]: c["fullname"] for c in courses["courses"]}
        for u in ups[:60]:
            lines.append("| %s | %s | %s |" % (name_map.get(u["course_id"], u["course_id"]), u.get("name"), u["time_text"]))
    else:
        lines.append("> 无新增（或站点未开放 core_course_get_updates_since 权限）。")
    lines.append("")

    # 2. Announcements (news forum; invisible to core_course_get_updates_since)
    lines.append("## 二、近 %d 天课程公告" % days)
    lines.append("")
    try:
        anns = announcements(cfg=cfg, courseids=cids, limit=5, since=now_epoch() - int(days) * 86400)
    except MoodleError as exc:
        anns = []
        lines.append("> 取公告失败：%s" % exc)
        lines.append("")
    if anns:
        for a in anns[:15]:
            body = a["message"].replace("\n", " ")
            if len(body) > 300:
                body = body[:300] + "…"
            lines.append("- **%s** ｜ %s ｜ %s" % (a["course_name"], a["time_text"], a["title"]))
            if body:
                lines.append("  > %s" % body)
        lines.append("")
        lines.append("> 公告完整内文请用 moodle_announcements。")
    else:
        lines.append("> 无新公告。")
    lines.append("")

    # 3/4. Assignments
    items = pending_report(cfg=cfg, ahead_days=ahead_days, courseids=cids)

    soon = [i for i in items if i["bucket"] == "due_soon"]
    overdue = [i for i in items if i["bucket"] == "overdue"]
    openitems = [i for i in items if i["bucket"] == "open"]
    done = [i for i in items if i["bucket"] == "done"]

    lines.append("## 三、未来 %d 天到期且未提交" % ahead_days)
    lines.append("")
    if soon:
        lines.append("| 课程 | 作业 | 截止 | 剩余 |")
        lines.append("|---|---|---|---|")
        for i in sorted(soon, key=lambda x: x["duedate"]):
            lines.append("| %s | %s | %s | %d 天 |" % (i["course_name"], i["name"], i["due_text"], i["days_left"]))
    else:
        lines.append("> 无临期未交作业。")
    lines.append("")

    lines.append("## 四、已过期仍未提交")
    lines.append("")
    if overdue:
        lines.append("| 课程 | 作业 | 截止 | 逾期 |")
        lines.append("|---|---|---|---|")
        for i in sorted(overdue, key=lambda x: x["duedate"], reverse=True):
            lines.append("| %s | %s | %s | %d 天 |" % (i["course_name"], i["name"], i["due_text"], abs(i["days_left"])))
    else:
        lines.append("> 无。")
    lines.append("")

    lines.append("## 五、未提交且无临期压力")
    lines.append("")
    if openitems:
        for i in sorted(openitems, key=lambda x: x["duedate"] or 9e18):
            lines.append("- %s ｜ %s ｜ 截止：%s" % (i["course_name"], i["name"], i["due_text"]))
    else:
        lines.append("> 无。")
    lines.append("")

    lines.append("## 六、统计")
    lines.append("")
    lines.append("- 已提交/已批改：%d" % len(done))
    lines.append("- 未提交合计：%d（临期 %d，逾期 %d，其他 %d）" % (
        len(soon) + len(overdue) + len(openitems), len(soon), len(overdue), len(openitems)))
    lines.append("")
    lines.append("> 局限：Turnitin(turnitintooltwo) 不在标准 Web Service 覆盖范围，需单独核对；quiz 状态见 moodle_quiz_status。")
    return "\n".join(lines)


# ---------------------------------------------------------------- Assignment submission (two-step confirm)

REQUIRED_WRITE_FUNCTIONS = (
    "mod_assign_save_submission",
    "mod_assign_submit_for_grading",
    "mod_assign_get_submission_status",
    "mod_assign_get_assignments",
)

CONFIRM_TTL_SECONDS = 900  # 15 minutes
_CONFIRMATIONS = {}

MOODLE_FILETYPE_GROUPS = {
    "archive": [".7z", ".bdoc", ".cdoc", ".ddoc", ".gtar", ".tgz", ".gz", ".gzip", ".hqx", ".rar", ".sit", ".tar", ".zip"],
    "audio": [".aac", ".aif", ".aiff", ".aifc", ".au", ".flac", ".m3u", ".m4a", ".mid", ".mp3", ".oga", ".ogg", ".ra", ".ram", ".rm", ".wav", ".wma"],
    "document": [".doc", ".docx", ".epub", ".gdoc", ".odt", ".ott", ".oth", ".pdf", ".rtf"],
    "image": [".ai", ".bmp", ".gdraw", ".gif", ".ico", ".jpe", ".jpeg", ".jpg", ".pct", ".pic", ".pict", ".png", ".svg", ".svgz", ".tif", ".tiff", ".webp"],
    "optimised_image": [".gif", ".jpe", ".jpeg", ".jpg", ".png"],
    "presentation": [".gslides", ".key", ".odp", ".otp", ".pps", ".ppt", ".pptx", ".pptm", ".potx", ".potm", ".ppam", ".ppsx", ".ppsm", ".pub", ".sxi", ".sti"],
    "sourcecode": [".c", ".cpp", ".cs", ".css", ".h", ".hpp", ".html", ".htm", ".java", ".js", ".json", ".m", ".php", ".py", ".rb", ".rs", ".sh", ".sql", ".swift", ".ts", ".xml", ".yaml", ".yml"],
    "spreadsheet": [".csv", ".gsheet", ".ods", ".ots", ".xls", ".xlsx", ".xlsm"],
    "text": [".txt", ".md", ".csv", ".rtf"],
    "video": [".3gp", ".avi", ".dv", ".f4v", ".flv", ".m4v", ".mkv", ".mov", ".mp4", ".mpe", ".mpeg", ".mpg", ".ogv", ".qt", ".rmvb", ".rv", ".swf", ".ts", ".webm", ".wmv"],
    "web_audio": [".aac", ".flac", ".mp3", ".m4a", ".oga", ".ogg", ".wav"],
    "web_file": [".css", ".html", ".htm", ".js", ".json", ".xhtml", ".xml"],
    "web_image": [".gif", ".jpe", ".jpeg", ".jpg", ".png", ".svg", ".svgz", ".webp"],
    "web_video": [".f4v", ".flv", ".m4v", ".mov", ".mp4", ".ogv", ".webm"],
}


def _normalize_nfc(text):
    return unicodedata.normalize("NFC", str(text or ""))


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _count_words(text):
    plain = re.sub(r"<[^>]+>", " ", str(text or ""))
    return len(re.findall(r"\S+", plain))


def expand_filetypes(raw_list):
    """Expand Moodle filetypeslist (extensions and group names) into a sorted list of lowercase .ext."""
    raw = str(raw_list or "").strip()
    if not raw:
        return []
    tokens = [t.strip().lower() for t in re.split(r"[,;\s]+", raw) if t.strip()]
    if "*" in tokens or "*.*" in tokens:
        return []
    out = set()
    for tok in tokens:
        key = tok[1:] if tok.startswith(".") else tok
        if key in MOODLE_FILETYPE_GROUPS:
            out.update(MOODLE_FILETYPE_GROUPS[key])
        elif "/" in tok:
            out.add(tok)
        elif tok.startswith("."):
            out.add(tok)
        else:
            out.add("." + tok)
    return sorted(out)


def _normalize_filepath(filepath):
    fp = str(filepath or "/").strip()
    if not fp.startswith("/"):
        fp = "/" + fp
    if not fp.endswith("/"):
        fp = fp + "/"
    return fp


def _format_file_label(filepath, filename):
    fp = _normalize_filepath(filepath)
    fn = _normalize_nfc(filename)
    if fp == "/":
        return fn
    return fp + fn


def _filename_matches_accepted(filename, accepted_list):
    """Check if filename matches any rule in accepted_list (.ext including .tar.gz, or MIME type with /)."""
    if not accepted_list:
        return True
    lower_name = str(filename or "").lower()
    guessed_mime, _ = mimetypes.guess_type(lower_name)
    guessed_mime = (guessed_mime or "").lower()
    for rule in accepted_list:
        r = str(rule or "").strip().lower()
        if not r:
            continue
        if r.startswith("."):
            if lower_name.endswith(r):
                return True
        elif "/" in r:
            if guessed_mime:
                if r.endswith("/*"):
                    if guessed_mime.startswith(r[:-1]):
                        return True
                elif guessed_mime == r:
                    return True
    return False


UPLOAD_DIRS_FILE = os.path.expanduser("~/.config/moodle-mcp/upload_dirs")


def _raw_allowed_dirs():
    """Folders files may be submitted from: Desktop, Downloads, plus one per line in UPLOAD_DIRS_FILE."""
    dirs = [os.path.expanduser("~/Desktop"), os.path.expanduser("~/Downloads")]
    try:
        with open(UPLOAD_DIRS_FILE, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    home = os.path.realpath(os.path.expanduser("~"))
    for line in lines:
        path = os.path.normpath(os.path.expanduser(line.strip())) if line.strip() else ""
        # Only folders strictly inside the home directory; never the home itself or a dot-folder.
        inside = path.startswith(home + os.sep) and not path[len(home) + 1:].startswith(".")
        if inside and path not in dirs:
            dirs.append(path)
    return dirs


def _allowed_dirs():
    resolved = []
    for d in _raw_allowed_dirs():
        norm_d = os.path.normpath(d)
        if os.path.islink(norm_d):
            continue
        resolved.append(os.path.realpath(norm_d))
    return resolved


def _check_no_symlink_components(raw_path, raw_roots):
    """Reject if any path component is a symlink (comparing only realpath-resolved non-symlink whitelist roots)."""
    # Strip trailing separators except root
    stripped = raw_path.rstrip(os.sep) or os.sep
    # Find if raw_path starts with a realpath-resolved allowed root without normalizing '..'
    start_prefix = None
    remainder = None
    candidates = []
    for d in raw_roots:
        norm_d = os.path.normpath(d)
        if os.path.islink(norm_d):
            continue
        real_d = os.path.realpath(norm_d)
        if real_d not in candidates:
            candidates.append(real_d)
    # Match longest prefix first
    candidates.sort(key=len, reverse=True)
    for base in candidates:
        base_clean = base.rstrip(os.sep) or os.sep
        if stripped == base_clean:
            start_prefix = base_clean
            remainder = ""
            break
        prefix_with_sep = base_clean + os.sep if base_clean != os.sep else os.sep
        if stripped.startswith(prefix_with_sep):
            start_prefix = base_clean
            remainder = stripped[len(prefix_with_sep):]
            break

    if start_prefix is not None:
        # Check every component under the trusted realpath root
        cur = start_prefix
        for part in remainder.split(os.sep):
            if not part or part == ".":
                continue
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise MoodleError("路徑中包含符號連結，拒絕存取：%s" % raw_path)
    else:
        # Path does not lexically start with any resolved whitelist root
        # Check every single component from filesystem root
        cur = os.sep
        for part in stripped.lstrip(os.sep).split(os.sep):
            if not part or part == ".":
                continue
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise MoodleError("路徑中包含符號連結，拒絕存取：%s" % raw_path)


def _validate_local_file(path_str, allowed_roots):
    """Validate a local file path: absolute, inside whitelist via realpath+commonpath, no symlink component, not directory."""
    if not isinstance(path_str, str) or not path_str.strip():
        raise MoodleError("檔案路徑無效（必須是非空字串）。")
    raw = path_str.strip()
    if not os.path.isabs(raw):
        raise MoodleError("檔案路徑必須是絕對路徑：%s" % raw)
    if os.path.islink(raw):
        raise MoodleError("不允許上傳符號連結：%s" % raw)

    # Check if the raw path exists via lstat
    if not os.path.lexists(raw):
        raise MoodleError("找不到檔案：%s" % raw)
    if os.path.isdir(raw):
        raise MoodleError("不允許上傳資料夾：%s" % raw)

    real_p = os.path.realpath(raw)
    matched_root = None
    for root in allowed_roots:
        norm_root = os.path.normpath(root)
        if os.path.islink(norm_root):
            continue
        real_root = os.path.realpath(norm_root)
        try:
            if os.path.commonpath([real_root, real_p]) == real_root:
                matched_root = real_root
                break
        except ValueError:
            continue
    if matched_root is None:
        raise MoodleError("檔案不在允許的白名單資料夾內：%s" % raw)

    raw_roots = _raw_allowed_dirs()
    _check_no_symlink_components(raw, raw_roots)

    if not os.path.isfile(real_p):
        raise MoodleError("路徑不是一般檔案：%s" % raw)

    filename = _normalize_nfc(os.path.basename(real_p))
    filesize = os.path.getsize(real_p)
    digest = _sha256_file(real_p)
    return {
        "raw_path": raw,
        "path": real_p,
        "filename": filename,
        "filesize": filesize,
        "sha256": digest,
    }


def _check_write_capabilities(cfg):
    """Verify site_info has all 4 required functions and uploadfiles=1, downloadfiles=1."""
    token = (cfg.get("token") or "").strip()
    try:
        info = get_site_info(cfg=cfg)
    except MoodleError as exc:
        raise MoodleError(sanitize_error(str(exc), token))

    missing = []
    funcs = set(f.get("name", "") for f in (info.get("functions") or []) if isinstance(f, dict))
    for req_fn in REQUIRED_WRITE_FUNCTIONS:
        if req_fn not in funcs:
            missing.append(req_fn)
    if not info.get("uploadfiles"):
        missing.append("uploadfiles!=1")
    if not info.get("downloadfiles"):
        missing.append("downloadfiles!=1")

    if missing:
        raise MoodleError("學校沒有開放寫入所需的網路服務功能（缺少：%s），寫入工具已關閉，唯讀工具仍可正常使用。" % ", ".join(missing))
    return info


def _find_assignment_by_cmid(cmid, cfg):
    """Resolve cmid (view.php?id=...) to (assignment_dict, course_dict). Never accepts assign_id."""
    try:
        target_cmid = int(cmid)
    except (TypeError, ValueError):
        raise MoodleError("cmid 必須是整數，收到：%r" % (cmid,))

    token = (cfg.get("token") or "").strip()
    try:
        courses_data = list_courses(cfg=cfg)
        cids = [c["id"] for c in courses_data["courses"]]
        if not cids:
            raise MoodleError("找不到任何已修課程，無法查詢 cmid=%d。" % target_cmid)
        raw = moodle_call("mod_assign_get_assignments", {"courseids": cids}, cfg=cfg)
    except MoodleError as exc:
        raise MoodleError(sanitize_error(str(exc), token))

    for course in (raw.get("courses") or []):
        for a in (course.get("assignments") or []):
            if a.get("cmid") is not None and int(a.get("cmid")) == target_cmid:
                return a, course

    raise MoodleError("找不到 cmid=%d 對應的作業。請確認網址 view.php?id= 後的數字（不接受混用 assign_id）。" % target_cmid)


def _parse_assign_configs(assign_dict, site_info=None):
    """Extract submission plugin configs from assignment['configs']."""
    cfg_map = {}
    for item in (assign_dict.get("configs") or []):
        if item.get("subtype") == "assignsubmission":
            plugin = item.get("plugin") or ""
            name = item.get("name") or ""
            cfg_map[(plugin, name)] = item.get("value")

    file_enabled = str(cfg_map.get(("file", "enabled"), "0")) == "1"
    onlinetext_enabled = str(cfg_map.get(("onlinetext", "enabled"), "0")) == "1"

    enabled_plugins = []
    if file_enabled:
        enabled_plugins.append("file")
    if onlinetext_enabled:
        enabled_plugins.append("onlinetext")

    def _to_int(val, default=0):
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    max_files = _to_int(cfg_map.get(("file", "maxfilesubmissions")), 0)
    raw_max_bytes = _to_int(cfg_map.get(("file", "maxsubmissionsizebytes")), 0)
    if raw_max_bytes == 0 and site_info:
        max_size_bytes = _to_int(site_info.get("usermaxuploadfilesize"), 0)
    else:
        max_size_bytes = raw_max_bytes

    filetypes_raw = str(cfg_map.get(("file", "filetypeslist")) or "").strip()
    accepted_extensions = expand_filetypes(filetypes_raw)

    wordlimit_enabled = str(cfg_map.get(("onlinetext", "wordlimitenabled"), "0")) == "1"
    wordlimit = _to_int(cfg_map.get(("onlinetext", "wordlimit")), 0) if wordlimit_enabled else 0

    return {
        "file_enabled": file_enabled,
        "onlinetext_enabled": onlinetext_enabled,
        "enabled_plugins": enabled_plugins,
        "max_files": max_files,
        "max_size_bytes": max_size_bytes,
        "filetypeslist_raw": filetypes_raw,
        "accepted_extensions": accepted_extensions,
        "wordlimit": wordlimit,
    }


def _extract_submission_content(sub_dict):
    """Extract existing files and online text from submission / teamsubmission dict."""
    files = []
    online_text = ""
    online_format = 1
    for plugin in (sub_dict.get("plugins") or []):
        ptype = plugin.get("type")
        if ptype == "file":
            for area in (plugin.get("fileareas") or []):
                if area.get("area") == "submission_files":
                    for f in (area.get("files") or []):
                        files.append({
                            "filepath": f.get("filepath") or "/",
                            "filename": _normalize_nfc(f.get("filename") or ""),
                            "filesize": int(f.get("filesize") or 0),
                            "timemodified": int(f.get("timemodified") or 0),
                            "modified_text": ts2s(f.get("timemodified")),
                            "fileurl": f.get("fileurl") or "",
                        })
        elif ptype == "onlinetext":
            for ef in (plugin.get("editorfields") or []):
                if ef.get("name") == "onlinetext":
                    online_text = ef.get("text") or ""
                    try:
                        online_format = int(ef.get("format", 1))
                    except (TypeError, ValueError):
                        online_format = 1
    return files, online_text, online_format


def _get_full_submission_status(cmid, cfg, site_info=None):
    """Fetch complete assignment metadata + live submission status by cmid."""
    token = (cfg.get("token") or "").strip()
    if site_info is None:
        try:
            site_info = get_site_info(cfg=cfg)
        except MoodleError as exc:
            raise MoodleError(sanitize_error(str(exc), token))

    assign, course = _find_assignment_by_cmid(cmid, cfg)
    assign_id = int(assign["id"])

    detail = detailed_submission_state(assign_id, cfg=cfg)
    teamsubmission_flag = bool(assign.get("teamsubmission")) or detail["has_team_sub"]

    files = detail["files"]
    online_text = detail["online_text"]
    online_format = detail["online_format"]
    pconf = _parse_assign_configs(assign, site_info=site_info)

    allow_from = int(assign.get("allowsubmissionsfromdate") or 0)
    duedate = int(assign.get("duedate") or 0)
    cutoffdate = int(assign.get("cutoffdate") or 0)
    extensionduedate = detail["extensionduedate"]
    effective_duedate = extensionduedate if extensionduedate else duedate
    effective_cutoff = max(cutoffdate, extensionduedate) if cutoffdate else 0

    gradingstatus = detail["gradingstatus"]
    graded = detail["graded"]

    status = detail["status"]
    timemodified = detail["timemodified"]
    canedit = detail["canedit"]
    locked = detail["locked"]
    cansubmit = detail["cansubmit"]
    submissionsenabled = detail["submissionsenabled"]
    submissiondrafts = bool(assign.get("submissiondrafts"))
    requiresubmissionstatement = bool(assign.get("requiresubmissionstatement"))
    submissionstatement = str(assign.get("submissionstatement") or "")

    return {
        "cmid": int(cmid),
        "assign_id": assign_id,
        "course_id": course.get("id"),
        "course_name": course.get("fullname") or course.get("shortname") or "",
        "assign_name": str(assign.get("name") or ""),
        "allowsubmissionsfromdate": allow_from,
        "allowsubmissionsfromdate_text": ts2s(allow_from),
        "duedate": duedate,
        "extensionduedate": extensionduedate,
        "effective_duedate": effective_duedate,
        "effective_duedate_text": ts2s(effective_duedate),
        "cutoffdate": cutoffdate,
        "effective_cutoff": effective_cutoff,
        "cutoffdate_text": ts2s(effective_cutoff),
        "canedit": canedit,
        "locked": locked,
        "cansubmit": cansubmit,
        "submissionsenabled": submissionsenabled,
        "status": status,
        "gradingstatus": gradingstatus,
        "graded": graded,
        "timemodified": timemodified,
        "timemodified_text": ts2s(timemodified),
        "teamsubmission": teamsubmission_flag,
        "submissiondrafts": submissiondrafts,
        "requiresubmissionstatement": requiresubmissionstatement,
        "submissionstatement": submissionstatement,
        "files": files,
        "online_text": online_text,
        "online_format": online_format,
        "enabled_plugins": pconf["enabled_plugins"],
        "file_enabled": pconf["file_enabled"],
        "onlinetext_enabled": pconf["onlinetext_enabled"],
        "max_files": pconf["max_files"],
        "filetypeslist_raw": pconf["filetypeslist_raw"],
        "accepted_extensions": pconf["accepted_extensions"],
        "max_size_bytes": pconf["max_size_bytes"],
        "wordlimit": pconf["wordlimit"],
    }


def _build_snapshot(info):
    files_sig = sorted(
        (_normalize_filepath(f["filepath"]), _normalize_nfc(f["filename"]), int(f["filesize"]), int(f["timemodified"]))
        for f in info["files"]
    )
    return {
        "timemodified": info["timemodified"],
        "status": info["status"],
        "canedit": info["canedit"],
        "locked": info["locked"],
        "cansubmit": info["cansubmit"],
        "submissiondrafts": info["submissiondrafts"],
        "requiresubmissionstatement": info["requiresubmissionstatement"],
        "submissionstatement_hash": _sha256_bytes((info["submissionstatement"] or "").encode("utf-8")),
        "existing_files_hash": _sha256_bytes(json.dumps(files_sig, ensure_ascii=False).encode("utf-8")),
        "online_text_hash": _sha256_bytes(info["online_text"].encode("utf-8")),
        "online_format": int(info["online_format"]),
        "file_enabled": bool(info["file_enabled"]),
        "onlinetext_enabled": bool(info["onlinetext_enabled"]),
        "max_files": int(info["max_files"]),
        "max_size_bytes": int(info["max_size_bytes"]),
        "accepted_extensions": list(info["accepted_extensions"]),
        "wordlimit": int(info["wordlimit"]),
    }


def _check_time_and_access_common(info, now):
    if info["teamsubmission"]:
        raise MoodleError("不支援小組作業（teamsubmission=1），拒絕寫入操作。")
    if info["allowsubmissionsfromdate"] and now < info["allowsubmissionsfromdate"]:
        raise MoodleError("作業尚未開放繳交（開放時間：%s）。" % info["allowsubmissionsfromdate_text"])
    if info["locked"]:
        raise MoodleError("作業已鎖定（locked=true），無法修改或送出。")
    if not info["submissionsenabled"]:
        raise MoodleError("此作業目前未開放繳交（submissionsenabled=false，可能已過關閉時間）。")


def _invalidate_old_confirmations(assign_id, kind):
    for rec in _CONFIRMATIONS.values():
        if rec["assign_id"] == assign_id and rec["kind"] == kind and not rec["used"]:
            rec["invalidated"] = True


def _validate_confirmation(confirm_id, expected_kind):
    if not confirm_id or confirm_id not in _CONFIRMATIONS:
        raise MoodleError("確認碼無效或不存在，請重新執行 prepare。")
    rec = _CONFIRMATIONS[confirm_id]
    if rec["invalidated"]:
        raise MoodleError("此確認碼已被新的 prepare 作廢，請使用最新的確認碼或重新 prepare。")
    if rec["used"]:
        raise MoodleError("此確認碼已使用過（一次性有效），請重新 prepare。")
    if time.time() > rec["expires_at"]:
        raise MoodleError("此確認碼已過期（超過 15 分鐘），請重新 prepare。")
    if rec["kind"] != expected_kind:
        raise MoodleError("確認碼種類不符（需要 %s，收到 %s），拒絕執行。" % (expected_kind, rec["kind"]))
    return rec


def submission_status_tool(cmid, cfg=None):
    """Pure read-only submission status for a cmid. Never issues any confirmation token."""
    cfg = cfg or load_config()
    info = _get_full_submission_status(cmid, cfg)
    public_files = [
        {
            "filepath": f["filepath"],
            "filename": f["filename"],
            "filesize": f["filesize"],
            "timemodified": f["timemodified"],
            "modified_text": f["modified_text"],
        }
        for f in info["files"]
    ]
    out = {
        "cmid": info["cmid"],
        "assign_id": info["assign_id"],
        "course_name": info["course_name"],
        "assign_name": info["assign_name"],
        "allowsubmissionsfromdate": info["allowsubmissionsfromdate"],
        "allowsubmissionsfromdate_text": info["allowsubmissionsfromdate_text"],
        "duedate": info["duedate"],
        "extensionduedate": info["extensionduedate"],
        "effective_duedate": info["effective_duedate"],
        "effective_duedate_text": info["effective_duedate_text"],
        "cutoffdate": info["effective_cutoff"],
        "cutoffdate_text": info["cutoffdate_text"],
        "canedit": info["canedit"],
        "locked": info["locked"],
        "cansubmit": info["cansubmit"],
        "submissionsenabled": info["submissionsenabled"],
        "status": info["status"],
        "gradingstatus": info["gradingstatus"],
        "graded": info["graded"],
        "teamsubmission": info["teamsubmission"],
        "submissiondrafts": info["submissiondrafts"],
        "requiresubmissionstatement": info["requiresubmissionstatement"],
        "submissionstatement": info["submissionstatement"],
        "submitted_files": public_files,
        "online_text": info["online_text"],
        "enabled_plugins": info["enabled_plugins"],
        "max_files": info["max_files"],
        "filetypeslist_raw": info["filetypeslist_raw"],
        "accepted_extensions": info["accepted_extensions"],
        "max_size_bytes": info["max_size_bytes"],
        "wordlimit": info["wordlimit"],
    }
    return json.dumps(out, ensure_ascii=False, indent=2)


def prepare_submission_tool(cmid, files=None, online_text=None, mode="append", cfg=None):
    """Read-only preview & validation before saving submission. Issues a 'save' confirm_id."""
    cfg = cfg or load_config()
    site_info = _check_write_capabilities(cfg)

    if mode not in ("append", "replace"):
        raise MoodleError("mode 必須是 'append' 或 'replace'，收到：%r" % (mode,))

    files_in = list(files or [])
    info = _get_full_submission_status(cmid, cfg, site_info=site_info)
    now = now_epoch()

    _check_time_and_access_common(info, now)
    if not info["canedit"]:
        raise MoodleError("目前無法編輯此作業（canedit=false，狀態：%s）。" % info["status"])
    if (not info["submissiondrafts"]) and info["requiresubmissionstatement"]:
        raise MoodleError("此作業不支援草稿（submissiondrafts=0）且需要同意繳交聲明，行動版 API 儲存無法附上聲明，拒絕寫入。")

    if online_text is not None and not str(online_text).strip():
        raise MoodleError("不允許傳入空白的 online_text，要清空線上文字請到 Moodle 網頁操作。")
    if mode == "replace" and info["files"] and not files_in:
        raise MoodleError("線上已有舊檔時，mode='replace' 的 files[] 必須至少提供一個檔案（不可用來刪檔）；若只想修改線上文字，請改用 mode='append'。")
    if mode == "replace" and not files_in and online_text is None:
        raise MoodleError("mode='replace' 時不能同時不提供檔案且不提供 online_text（禁止清空繳交）。")
    if mode == "append" and not files_in and online_text is None:
        raise MoodleError("請至少提供一個檔案或 online_text。")

    # Validate local files
    allowed_roots = _allowed_dirs()
    local_files = []
    seen_names = set()
    for p in files_in:
        lf = _validate_local_file(p, allowed_roots)
        if lf["filename"] in seen_names:
            raise MoodleError("同一批上傳清單中有重複檔名：%s" % lf["filename"])
        seen_names.add(lf["filename"])
        local_files.append(lf)

    if local_files and not info["file_enabled"]:
        raise MoodleError("此作業未啟用檔案繳交方式。")

    # Validate extensions & sizes
    accepted_exts = info["accepted_extensions"]
    max_size = info["max_size_bytes"]
    for lf in local_files:
        if accepted_exts and not _filename_matches_accepted(lf["filename"], accepted_exts):
            ext = os.path.splitext(lf["filename"])[1].lower()
            raise MoodleError("檔案 %s 的副檔名 (%s) 不在允許範圍內（允許：%s）。" % (
                lf["filename"], ext or "無副檔名", ", ".join(accepted_exts)
            ))
        if max_size > 0 and lf["filesize"] > max_size:
            raise MoodleError("檔案 %s 大小 (%d bytes) 超過上限 (%d bytes)。" % (
                lf["filename"], lf["filesize"], max_size
            ))

    # Validate online_text
    if online_text is not None:
        if not info["onlinetext_enabled"]:
            raise MoodleError("此作業未啟用線上文字繳交方式。")
        if info["wordlimit"] > 0 and _count_words(online_text) > info["wordlimit"]:
            raise MoodleError("線上文字字數 (%d) 超過上限 (%d)。" % (
                _count_words(online_text), info["wordlimit"]
            ))
        target_online_text = str(online_text)
        target_online_format = 1
    else:
        # 未對照 Moodle 原始碼：沒給新文字時若有現有線上文字，原樣帶回 plugindata 以防被清空
        target_online_text = info["online_text"]
        target_online_format = int(info["online_format"])

    existing_files = info["files"]
    existing_names = [f["filename"] for f in existing_files]
    existing_labels = [_format_file_label(f["filepath"], f["filename"]) for f in existing_files]
    new_names = [lf["filename"] for lf in local_files]

    if mode == "append":
        existing_set = set(existing_names)
        for nm in new_names:
            if nm in existing_set:
                raise MoodleError("mode='append' 時新檔名與線上舊檔撞名：%s（請改名或改用 replace 模式）。" % nm)
        kept_existing_files = list(existing_files)
        removed_files = []
        final_files = existing_labels + new_names
    else:
        kept_existing_files = []
        removed_files = list(existing_labels)
        final_files = list(new_names)

    if info["max_files"] > 0 and len(final_files) > info["max_files"]:
        raise MoodleError("檔案總數 (%d) 超過上限 (%d)。" % (len(final_files), info["max_files"]))

    snapshot = _build_snapshot(info)
    _invalidate_old_confirmations(info["assign_id"], "save")
    _invalidate_old_confirmations(info["assign_id"], "submit")

    drafts_mode = "draft" if info["submissiondrafts"] else "save_is_final"
    online_text_preview = "不變" if online_text is None else target_online_text[:200]

    confirm_id = secrets.token_urlsafe(16)
    created_at = time.time()
    _CONFIRMATIONS[confirm_id] = {
        "confirm_id": confirm_id,
        "kind": "save",
        "cmid": info["cmid"],
        "assign_id": info["assign_id"],
        "assign_name": info["assign_name"],
        "created_at": created_at,
        "expires_at": created_at + CONFIRM_TTL_SECONDS,
        "used": False,
        "invalidated": False,
        "snapshot": snapshot,
        "mode": mode,
        "drafts_mode": drafts_mode,
        "online_text_preview": online_text_preview,
        "local_files": local_files,
        "kept_existing_files": kept_existing_files,
        "final_files": final_files,
        "removed_files": removed_files,
        "online_text_arg": online_text,
        "target_online_text": target_online_text,
        "target_online_format": target_online_format,
        "onlinetext_enabled": info["onlinetext_enabled"],
        "file_enabled": info["file_enabled"],
    }

    overdue = bool(info["effective_duedate"] and now > info["effective_duedate"])
    warnings = []
    if not info["submissiondrafts"]:
        warnings.append("【注意】這份作業儲存就等於送出（submissiondrafts=0）。")
    if mode == "replace" and removed_files:
        warnings.append("【警告：以下線上舊檔將會被移除】%s" % ", ".join(removed_files))
    if overdue:
        warnings.append("【提醒】已超過截止時間（%s），本次為逾期繳交。" % info["effective_duedate_text"])

    out = {
        "confirm_id": confirm_id,
        "kind": "save",
        "expires_in_seconds": CONFIRM_TTL_SECONDS,
        "cmid": info["cmid"],
        "assign_id": info["assign_id"],
        "assign_name": info["assign_name"],
        "effective_duedate_text": info["effective_duedate_text"],
        "overdue": overdue,
        "mode": mode,
        "drafts_mode": drafts_mode,
        "submissiondrafts": info["submissiondrafts"],
        "final_files": final_files,
        "removed_files": removed_files,
        "local_files_detail": [
            {"filename": lf["filename"], "filesize": lf["filesize"], "sha256": lf["sha256"]}
            for lf in local_files
        ],
        "online_text_preview": online_text_preview,
        "warnings": warnings,
    }
    return json.dumps(out, ensure_ascii=False, indent=2)


def save_submission_tool(
    confirm_id,
    cmid,
    assign_name,
    mode,
    final_files,
    removed_files,
    online_text_preview,
    drafts_mode,
    cfg=None,
):
    """Execute actual submission save after strict confirmation, parameter, and snapshot checks."""
    cfg = cfg or load_config()
    token = (cfg.get("token") or "").strip()
    site_info = _check_write_capabilities(cfg)

    rec = _validate_confirmation(confirm_id, "save")

    # Verify all confirmation-box parameters match preview
    try:
        cmid_int = int(cmid)
    except (TypeError, ValueError):
        raise MoodleError("參數不一致：cmid 格式錯誤。")

    norm_final = [_normalize_nfc(x) for x in (final_files or [])]
    norm_removed = [_normalize_nfc(x) for x in (removed_files or [])]

    mismatches = []
    if cmid_int != rec["cmid"]:
        mismatches.append("cmid 不一致（預期 %s，收到 %s）" % (rec["cmid"], cmid_int))
    if str(assign_name or "") != rec["assign_name"]:
        mismatches.append("assign_name 不一致（預期 %r，收到 %r）" % (rec["assign_name"], assign_name))
    if str(mode or "") != rec["mode"]:
        mismatches.append("mode 不一致（預期 %r，收到 %r）" % (rec["mode"], mode))
    if norm_final != rec["final_files"]:
        mismatches.append("final_files 不一致（預期 %r，收到 %r）" % (rec["final_files"], norm_final))
    if norm_removed != rec["removed_files"]:
        mismatches.append("removed_files 不一致（預期 %r，收到 %r）" % (rec["removed_files"], norm_removed))
    if str(online_text_preview if online_text_preview is not None else "") != rec["online_text_preview"]:
        mismatches.append("online_text_preview 不一致（預期 %r，收到 %r）" % (
            rec["online_text_preview"], online_text_preview
        ))
    if str(drafts_mode or "") != rec["drafts_mode"]:
        mismatches.append("drafts_mode 不一致（預期 %r，收到 %r）" % (rec["drafts_mode"], drafts_mode))
    if mismatches:
        raise MoodleError("確認參數與預覽不一致，拒絕寫入：%s" % "；".join(mismatches))

    # Re-read live online state & compare snapshot
    live_info = _get_full_submission_status(cmid_int, cfg, site_info=site_info)
    now = now_epoch()
    _check_time_and_access_common(live_info, now)
    if not live_info["canedit"]:
        raise MoodleError("作業目前無法編輯（canedit=false），請重新 prepare。")

    live_snapshot = _build_snapshot(live_info)
    if live_snapshot != rec["snapshot"]:
        rec["invalidated"] = True
        raise MoodleError("線上作業狀態或設定在 prepare 後已變更（快照不一致），確認碼已作廢，拒絕寫入，請重新 prepare。")

    # Re-verify local file paths (whitelist + no symlink) and hashes
    allowed_roots = _allowed_dirs()
    for lf in rec["local_files"]:
        check_path = lf.get("raw_path") or lf["path"]
        current = _validate_local_file(check_path, allowed_roots)
        if current["filesize"] != lf["filesize"] or current["sha256"] != lf["sha256"]:
            raise MoodleError("本機檔案在 prepare 後已變更（%s），拒絕寫入，請重新 prepare。" % lf["filename"])

    # Consume confirmation token & invalidate old submit tokens before any write attempt
    rec["used"] = True
    _invalidate_old_confirmations(rec["assign_id"], "submit")

    live_file_enabled = bool(live_info["file_enabled"])
    live_onlinetext_enabled = bool(live_info["onlinetext_enabled"])

    # Download kept existing files first; abort everything if any download fails
    tmpdir = tempfile.mkdtemp(prefix="moodle_mcp_save_")
    try:
        downloaded_existing = []
        for idx, ef in enumerate(rec["kept_existing_files"]):
            dest_path = os.path.join(tmpdir, "existing_%d" % idx)
            download_existing_file(
                ef["fileurl"], dest_path, ef["filesize"], cfg=cfg, filename=ef["filename"]
            )
            downloaded_existing.append((dest_path, ef))

        # Re-check local file path safety & hashes right before uploading
        allowed_roots = _allowed_dirs()
        for lf in rec["local_files"]:
            check_path = lf.get("raw_path") or lf["path"]
            current = _validate_local_file(check_path, allowed_roots)
            if current["filesize"] != lf["filesize"] or current["sha256"] != lf["sha256"]:
                raise MoodleError("上傳前複檢失敗：本機檔案已變更（%s），拒絕寫入。" % lf["filename"])

        # Upload kept existing files + new local files into the same draft area
        draft_itemid = 0
        if live_file_enabled and (downloaded_existing or rec["local_files"]):
            for local_tmp, ef in downloaded_existing:
                draft_itemid, _ = moodle_upload_file(
                    local_tmp, ef["filename"], filepath=ef["filepath"], itemid=draft_itemid, cfg=cfg
                )
            for lf in rec["local_files"]:
                draft_itemid, _ = moodle_upload_file(
                    lf["path"], lf["filename"], filepath="/", itemid=draft_itemid, cfg=cfg
                )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # Build plugindata using live settings
    plugindata = {}
    if live_file_enabled and draft_itemid:
        plugindata["files_filemanager"] = draft_itemid
    if live_onlinetext_enabled and (rec["online_text_arg"] is not None or rec["target_online_text"] != ""):
        # 未對照 Moodle 原始碼：沒給新文字時若有現有線上文字，原樣帶回 plugindata 以防被清空
        plugindata["onlinetext_editor"] = {
            "text": rec["target_online_text"],
            "format": int(rec["target_online_format"]),
            "itemid": 0,
        }

    try:
        moodle_write_call(
            "mod_assign_save_submission",
            {"assignmentid": rec["assign_id"], "plugindata": plugindata},
            cfg=cfg,
        )
    except MoodleError as exc:
        raise MoodleError(sanitize_error(str(exc), token))

    # Post-save verification (NO retry); wrap in try/except so read-back failure never hides a successful write
    try:
        after_info = _get_full_submission_status(cmid_int, cfg, site_info=site_info)
    except Exception as exc:
        err_msg = sanitize_error(str(exc), token)
        out = {
            "ok": True,
            "written": True,
            "verified": False,
            "cmid": rec["cmid"],
            "assign_id": rec["assign_id"],
            "assign_name": rec["assign_name"],
            "status": "unknown",
            "submissiondrafts": live_info["submissiondrafts"],
            "saved_files": [],
            "online_text_preview": "",
            "mismatches": ["讀回驗證失敗：%s" % err_msg],
            "message": "已寫入 Moodle，但讀回驗證失敗，請到網頁核對。（錯誤：%s）" % err_msg,
        }
        return json.dumps(out, ensure_ascii=False, indent=2)

    expected_map = {}
    for ef in rec["kept_existing_files"]:
        key = (_normalize_filepath(ef["filepath"]), _normalize_nfc(ef["filename"]))
        expected_map[key] = int(ef["filesize"])
    for lf in rec["local_files"]:
        key = ("/", _normalize_nfc(lf["filename"]))
        expected_map[key] = int(lf["filesize"])

    actual_map = {}
    for f in after_info["files"]:
        key = (_normalize_filepath(f["filepath"]), _normalize_nfc(f["filename"]))
        actual_map[key] = int(f["filesize"])

    verify_diffs = []
    for key, exp_sz in sorted(expected_map.items()):
        label = _format_file_label(key[0], key[1])
        if key not in actual_map:
            verify_diffs.append("缺少檔案：%s" % label)
        elif actual_map[key] != exp_sz:
            verify_diffs.append("檔案大小不符：%s（預期 %d，實際 %d）" % (label, exp_sz, actual_map[key]))
    for key in sorted(actual_map.keys()):
        if key not in expected_map:
            label = _format_file_label(key[0], key[1])
            verify_diffs.append("多出未預期的檔案：%s" % label)

    if live_onlinetext_enabled and (rec["online_text_arg"] is not None or rec["target_online_text"] != ""):
        if after_info["online_text"] != rec["target_online_text"]:
            verify_diffs.append("線上文字與預期不一致")
        if int(after_info["online_format"]) != int(rec["target_online_format"]):
            verify_diffs.append(
                "線上文字格式與預期不一致（預期 %s，實際 %s）"
                % (rec["target_online_format"], after_info["online_format"])
            )

    if (not live_info["submissiondrafts"]) and after_info["status"] != "submitted":
        verify_diffs.append(
            "儲存即送出模式（submissiondrafts=0）但儲存後狀態為 %s，非預期的 submitted"
            % after_info["status"]
        )

    out = {
        "ok": len(verify_diffs) == 0,
        "written": True,
        "verified": len(verify_diffs) == 0,
        "cmid": after_info["cmid"],
        "assign_id": after_info["assign_id"],
        "assign_name": after_info["assign_name"],
        "status": after_info["status"],
        "submissiondrafts": after_info["submissiondrafts"],
        "saved_files": [
            {"filename": f["filename"], "filesize": f["filesize"], "filepath": f["filepath"]}
            for f in after_info["files"]
        ],
        "online_text_preview": after_info["online_text"][:200],
        "mismatches": verify_diffs,
    }
    return json.dumps(out, ensure_ascii=False, indent=2)


def prepare_final_submit_tool(cmid, cfg=None):
    """Prepare preview for final submission (submit for grading). Issues a 'submit' confirm_id."""
    cfg = cfg or load_config()
    site_info = _check_write_capabilities(cfg)
    info = _get_full_submission_status(cmid, cfg, site_info=site_info)
    now = now_epoch()

    _check_time_and_access_common(info, now)
    if info["graded"]:
        raise MoodleError("此作業已評分（gradingstatus=%s），無法再次送出評分。" % info["gradingstatus"])
    if not info["submissiondrafts"]:
        raise MoodleError("此作業不採草稿制（submissiondrafts=0），儲存即送出，不適用送出評分。")
    if not info["cansubmit"]:
        raise MoodleError("目前無法送出評分（cansubmit=false，狀態：%s）。" % info["status"])
    if info["status"] != "draft":
        raise MoodleError("只有草稿狀態（draft）才能送出評分（目前狀態：%s；若為 reopened，請先儲存為草稿）。" % info["status"])
    if not info["files"] and not (info["online_text"] or "").strip():
        raise MoodleError("目前線上沒有已儲存的檔案或文字，無法送出評分。")

    final_files = [_format_file_label(f["filepath"], f["filename"]) for f in info["files"]]
    drafts_mode = "draft" if info["submissiondrafts"] else "save_is_final"
    online_text_preview = info["online_text"][:200]
    snapshot = _build_snapshot(info)
    _invalidate_old_confirmations(info["assign_id"], "submit")

    confirm_id = secrets.token_urlsafe(16)
    created_at = time.time()
    _CONFIRMATIONS[confirm_id] = {
        "confirm_id": confirm_id,
        "kind": "submit",
        "cmid": info["cmid"],
        "assign_id": info["assign_id"],
        "assign_name": info["assign_name"],
        "created_at": created_at,
        "expires_at": created_at + CONFIRM_TTL_SECONDS,
        "used": False,
        "invalidated": False,
        "snapshot": snapshot,
        "final_files": final_files,
        "drafts_mode": drafts_mode,
        "online_text_preview": online_text_preview,
        "online_text": info["online_text"],
        "submissionstatement": info["submissionstatement"],
    }

    out = {
        "confirm_id": confirm_id,
        "kind": "submit",
        "expires_in_seconds": CONFIRM_TTL_SECONDS,
        "cmid": info["cmid"],
        "assign_id": info["assign_id"],
        "assign_name": info["assign_name"],
        "status": info["status"],
        "drafts_mode": drafts_mode,
        "final_files": final_files,
        "submitted_files_detail": [
            {"filename": f["filename"], "filesize": f["filesize"], "filepath": f["filepath"]}
            for f in info["files"]
        ],
        "online_text_preview": online_text_preview,
        "submissionstatement": info["submissionstatement"],
        "warning": "送出後不能再改。請確認以上已儲存的檔案與文字無誤，並同意繳交聲明。",
    }
    return json.dumps(out, ensure_ascii=False, indent=2)


def submit_for_grading_tool(
    confirm_id,
    cmid,
    assign_name,
    final_files,
    online_text_preview,
    drafts_mode,
    cfg=None,
):
    """Execute final submission (mod_assign_submit_for_grading) with acceptsubmissionstatement=1."""
    cfg = cfg or load_config()
    token = (cfg.get("token") or "").strip()
    site_info = _check_write_capabilities(cfg)

    rec = _validate_confirmation(confirm_id, "submit")

    try:
        cmid_int = int(cmid)
    except (TypeError, ValueError):
        raise MoodleError("參數不一致：cmid 格式錯誤。")

    norm_final = [_normalize_nfc(x) for x in (final_files or [])]
    mismatches = []
    if cmid_int != rec["cmid"]:
        mismatches.append("cmid 不一致（預期 %s，收到 %s）" % (rec["cmid"], cmid_int))
    if str(assign_name or "") != rec["assign_name"]:
        mismatches.append("assign_name 不一致（預期 %r，收到 %r）" % (rec["assign_name"], assign_name))
    if norm_final != rec["final_files"]:
        mismatches.append("final_files 不一致（預期 %r，收到 %r）" % (rec["final_files"], norm_final))
    if str(online_text_preview if online_text_preview is not None else "") != rec["online_text_preview"]:
        mismatches.append("online_text_preview 不一致（預期 %r，收到 %r）" % (
            rec["online_text_preview"], online_text_preview
        ))
    if str(drafts_mode or "") != rec["drafts_mode"]:
        mismatches.append("drafts_mode 不一致（預期 %r，收到 %r）" % (rec["drafts_mode"], drafts_mode))
    if mismatches:
        raise MoodleError("確認參數與預覽不一致，拒絕送出：%s" % "；".join(mismatches))

    live_info = _get_full_submission_status(cmid_int, cfg, site_info=site_info)
    now = now_epoch()
    _check_time_and_access_common(live_info, now)
    if (
        live_info["graded"]
        or (not live_info["submissiondrafts"])
        or (not live_info["cansubmit"])
        or live_info["status"] != "draft"
    ):
        raise MoodleError("作業狀態已變更，目前無法送出評分，請重新 prepare。")

    live_snapshot = _build_snapshot(live_info)
    if live_snapshot != rec["snapshot"]:
        rec["invalidated"] = True
        raise MoodleError("線上作業狀態或設定在 prepare 後已變更（快照不一致），確認碼已作廢，拒絕送出，請重新 prepare。")

    rec["used"] = True

    try:
        moodle_write_call(
            "mod_assign_submit_for_grading",
            {"assignmentid": rec["assign_id"], "acceptsubmissionstatement": 1},
            cfg=cfg,
        )
    except MoodleError as exc:
        raise MoodleError(sanitize_error(str(exc), token))

    try:
        after_info = _get_full_submission_status(cmid_int, cfg, site_info=site_info)
    except Exception as exc:
        err_msg = sanitize_error(str(exc), token)
        out = {
            "ok": True,
            "written": True,
            "verified": False,
            "cmid": rec["cmid"],
            "assign_id": rec["assign_id"],
            "assign_name": rec["assign_name"],
            "status": "unknown",
            "final_files": list(rec["final_files"]),
            "message": "已寫入 Moodle，但讀回驗證失敗，請到網頁核對。（錯誤：%s）" % err_msg,
        }
        return json.dumps(out, ensure_ascii=False, indent=2)

    verified = after_info["status"] == "submitted"
    out = {
        "ok": verified,
        "written": True,
        "verified": verified,
        "cmid": after_info["cmid"],
        "assign_id": after_info["assign_id"],
        "assign_name": after_info["assign_name"],
        "status": after_info["status"],
        "final_files": [_format_file_label(f["filepath"], f["filename"]) for f in after_info["files"]],
        "message": "已送出評分。" if verified else ("送出後狀態為 %s，非預期的 submitted。" % after_info["status"]),
    }
    return json.dumps(out, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- Tool definitions

TOOLS = [
    {
        "name": "moodle_setup_guide",
        "description": "Step-by-step guide for obtaining a Moodle web-service access token and wiring it into this server (browser UI path, SSO caveat, config.json and environment-variable options). Needs no token, so it always works. Call this whenever another tool returns TOKEN_MISSING, or when the user is setting the server up for the first time, and relay the steps to the user one by one.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "moodle_config_status",
        "description": "Self-check of the local configuration: config.json path/existence/parse result, MOODLE_URL and MOODLE_TOKEN environment variables, effective URL, where the token came from, whether it is still a placeholder, and its length. The token is masked to the first 4 characters. Needs no token. Call it before setup troubleshooting, or when another tool returns TOKEN_MISSING, then follow its verdict (usually: call moodle_setup_guide).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "moodle_site_info",
        "description": "Validate the Moodle token and return site name, version, current user and the web-service functions the account may call (diagnostics).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "moodle_list_courses",
        "description": "List every course the account is enrolled in (id, shortname, fullname).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "moodle_recent_updates",
        "description": "Content added or updated in the last N days (assignments, resources, and course announcements from the news forum, component=announcement), newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "How many days to look back (default 7)", "default": 7},
                "course_ids": {"type": "array", "items": {"type": "integer"}, "description": "Restrict to these course ids; omit for all courses"},
                "include_announcements": {"type": "boolean", "description": "Also include announcement posts (default true)", "default": True},
            },
        },
    },
    {
        "name": "moodle_announcements",
        "description": "Teacher announcements (the course news forum): title, author, time and full text with HTML stripped, newest first. Use this to find exam scope, schedule changes and notices that moodle_recent_updates cannot show.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {"type": "integer", "description": "One course id; omit for all enrolled courses"},
                "limit": {"type": "integer", "description": "Max announcements per course (default 5, max 50)", "default": 5},
                "days": {"type": "integer", "description": "Only announcements from the last N days; omit for no date limit"},
                "max_chars": {"type": "integer", "description": "Truncate each announcement body to this many characters (default 2000)", "default": 2000},
            },
        },
    },
    {
        "name": "moodle_pending_assignments",
        "description": "Unsubmitted assignments split into due soon / overdue / no pressure, with deadline and days remaining.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ahead_days": {"type": "integer", "description": "Due-soon window in days (default 14)", "default": 14},
                "course_ids": {"type": "array", "items": {"type": "integer"}, "description": "Restrict to these course ids; omit for all courses"},
            },
        },
    },
    {
        "name": "moodle_weekly_digest",
        "description": "One-shot brief: recent additions + due soon + overdue + counts. Best starting point.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "How many days of additions to look back (default 7)", "default": 7},
                "ahead_days": {"type": "integer", "description": "Due-soon window in days (default 14)", "default": 14},
            },
        },
    },
    {
        "name": "moodle_quiz_status",
        "description": "Per-quiz attempt state from mod_quiz_get_user_attempts: submitted / in_progress / not_attempted / attempt_abandoned, with best grade. Closes the quiz blind spot left by the assignment API.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_ids": {"type": "array", "items": {"type": "integer"}, "description": "Restrict to these course ids; omit for all courses"},
                "only_pending": {"type": "boolean", "description": "Return only quizzes without a finished attempt (default false)", "default": False},
            },
        },
    },
    {
        "name": "moodle_course_files",
        "description": "Section structure and files of one course (filename, token-bearing download URL, modified time). Metadata only: nothing is downloaded.",
        "inputSchema": {
            "type": "object",
            "properties": {"course_id": {"type": "integer", "description": "Course id"}},
            "required": ["course_id"],
        },
    },
    {
        "name": "moodle_download_week",
        "description": "Download course files into a local folder: each section gets a Week N subfolder (unnumbered blocks keep their own title, e.g. Online Judge Questions), with assignment attachments included. Verifies sizes and skips files already present. Omit dest_root to list what would be downloaded.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "course_id": {"type": "integer", "description": "Course id"},
                "week": {"type": ["integer", "string"], "description": "Week number, e.g. 6 or \"Week 6\"; use all for every week"},
                "dest_root": {"type": "string", "description": "Local root folder, e.g. U:\\OneDrive\\...\\CIS221 Calculus; omit to list only"},
                "overwrite": {"type": "boolean", "description": "Reserved; files of identical size are skipped by default"},
            },
            "required": ["course_id", "week"],
        },
    },
    {
        "name": "moodle_submission_status",
        "description": "Read-only detailed submission status for one assignment by cmid (the id in view.php?id=...). Never issues a confirmation token.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmid": {"type": "integer", "description": "Course module id from assignment URL view.php?id=<cmid>"},
            },
            "required": ["cmid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "moodle_prepare_submission",
        "description": "Validate local files and online assignment state without writing to Moodle. Returns a preview and a 15-minute one-time save confirm_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmid": {"type": "integer", "description": "Course module id from assignment URL view.php?id=<cmid>"},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Absolute local file paths inside whitelisted folders", "default": []},
                "online_text": {"type": "string", "description": "Optional online text content; omit to preserve existing online text"},
                "mode": {"type": "string", "enum": ["append", "replace"], "description": "append keeps existing files; replace overwrites them", "default": "append"},
            },
            "required": ["cmid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "moodle_save_submission",
        "description": "Upload files and save assignment submission using a save confirm_id from moodle_prepare_submission. Parameters must exactly match the preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string", "description": "One-time save confirmation id from moodle_prepare_submission"},
                "cmid": {"type": "integer", "description": "Course module id"},
                "assign_name": {"type": "string", "description": "Assignment name matching the preview"},
                "mode": {"type": "string", "enum": ["append", "replace"], "description": "Submission mode matching the preview"},
                "final_files": {"type": "array", "items": {"type": "string"}, "description": "Final file list matching the preview"},
                "removed_files": {"type": "array", "items": {"type": "string"}, "description": "Removed file list matching the preview"},
                "online_text_preview": {"type": "string", "description": "First 200 chars of online text, or '不變' if unchanged"},
                "drafts_mode": {"type": "string", "enum": ["draft", "save_is_final"], "description": "Draft mode matching the preview"},
            },
            "required": [
                "confirm_id",
                "cmid",
                "assign_name",
                "mode",
                "final_files",
                "removed_files",
                "online_text_preview",
                "drafts_mode",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "moodle_prepare_final_submit",
        "description": "Prepare preview for final submission (submit for grading) of a draft assignment. Returns a 15-minute one-time submit confirm_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmid": {"type": "integer", "description": "Course module id from assignment URL view.php?id=<cmid>"},
            },
            "required": ["cmid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "moodle_submit_for_grading",
        "description": "Finalize and submit a draft assignment for grading with acceptsubmissionstatement=1 using a submit confirm_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_id": {"type": "string", "description": "One-time submit confirmation id from moodle_prepare_final_submit"},
                "cmid": {"type": "integer", "description": "Course module id"},
                "assign_name": {"type": "string", "description": "Assignment name matching the preview"},
                "final_files": {"type": "array", "items": {"type": "string"}, "description": "Currently saved file list matching the preview"},
                "online_text_preview": {"type": "string", "description": "First 200 chars of currently saved online text matching the preview"},
                "drafts_mode": {"type": "string", "enum": ["draft", "save_is_final"], "description": "Draft mode matching the preview"},
            },
            "required": [
                "confirm_id",
                "cmid",
                "assign_name",
                "final_files",
                "online_text_preview",
                "drafts_mode",
            ],
            "additionalProperties": False,
        },
    },
]

TOOL_MAP = {t["name"]: t for t in TOOLS}


def call_tool(name, args):
    args = args or {}

    if name == "moodle_setup_guide":
        return SETUP_GUIDE

    if name == "moodle_config_status":
        return config_report()

    cfg = load_config()

    if name == "moodle_site_info":
        info = get_site_info(cfg=cfg)
        funcs = info.get("functions") or []
        text = "站点：%s\n账号：%s (userid=%s)\nMoodle 版本：%s\nuploadfiles：%s\ndownloadfiles：%s\n可用函数数：%d\n\n%s" % (
            info.get("sitename"), info.get("username"), info.get("userid"),
            info.get("release") or "未知",
            info.get("uploadfiles"), info.get("downloadfiles"),
            len(funcs),
            "\n".join(sorted(f.get("name", "") for f in funcs)) or "（函数清单未返回，可能服务未包含具体函数白名单）",
        )
        return text

    if name == "moodle_list_courses":
        data = list_courses(cfg=cfg)
        lines = ["共 %d 门课程" % len(data["courses"]), ""]
        for c in data["courses"]:
            lines.append("- [%s] %s（ID %s）" % (c["shortname"], c["fullname"], c["id"]))
        return "\n".join(lines)

    if name == "moodle_announcements":
        cid = args.get("course_id")
        days = args.get("days")
        max_chars = max(100, int(args.get("max_chars", 2000)))
        rows = announcements(
            cfg=cfg,
            courseids=[int(cid)] if cid is not None else None,
            limit=int(args.get("limit", 5)),
            since=(now_epoch() - int(days) * 86400) if days else None,
        )
        if not rows:
            return "没有找到课程公告（该课程可能没有公告论坛，或所选时间内没有新公告）。"
        out = []
        for r in rows:
            body = r["message"]
            if len(body) > max_chars:
                body = body[:max_chars] + "…（已截断，全文见链接）"
            out.append("## [%s] %s\n- 时间：%s ｜ 发布：%s%s\n- 链接：%s\n\n%s" % (
                r["course_name"], r["title"], r["time_text"], r.get("author") or "未知",
                " ｜ 置顶" if r["pinned"] else "", r.get("url") or "-", body or "（无内文）"))
        return "\n\n---\n\n".join(out)

    if name == "moodle_recent_updates":
        rows = recent_updates(cfg=cfg, days=int(args.get("days", 7)), courseids=args.get("course_ids"),
                              include_announcements=args.get("include_announcements", True))
        if not rows:
            return "近 %s 天无新增内容，或该站点未开放 core_course_get_updates_since。" % args.get("days", 7)
        return json.dumps(rows, ensure_ascii=False, indent=2)

    if name == "moodle_pending_assignments":
        items = pending_report(cfg=cfg, ahead_days=int(args.get("ahead_days", 14)), courseids=args.get("course_ids"))
        items = [i for i in items if not i["submitted"]]
        slim = [{
            "course": i["course_name"], "name": i["name"], "cmid": i.get("cmid"),
            "due": i["due_text"], "bucket": i["bucket"], "days_left": i["days_left"],
            "status": i["status"],
        } for i in items]
        if not slim:
            return "无未提交作业。"
        return json.dumps(slim, ensure_ascii=False, indent=2)

    if name == "moodle_weekly_digest":
        return render_digest(days=int(args.get("days", 7)), ahead_days=int(args.get("ahead_days", 14)), cfg=cfg)

    if name == "moodle_quiz_status":
        rows = quiz_report(cfg=cfg, courseids=args.get("course_ids"))
        if args.get("only_pending"):
            rows = [r for r in rows if r.get("state") != "submitted"]
        if not rows:
            return "无测验记录。"
        lines = ["| 课程 | 测验 | 状态 | 开放窗口 | 尝试 | 最佳分 | 交卷时间 |", "|---|---|---|---|---|---|---|"]
        label = {"submitted": "已交", "in_progress": "进行中", "not_attempted": "未开始",
                 "attempt_abandoned": "尝试已放弃", "unverifiable": "不可判定"}
        for r in rows:
            score = "-" if r.get("best_grade") is None else "%s/%s" % (r["best_grade"], r.get("max_grade"))
            state_txt = label.get(r["state"], r["state"])
            if r.get("expired"):
                state_txt += "（窗口已关闭）"
            window = "%s ~ %s" % ((r.get("opens_at") or "?"), (r.get("closes_at") or "?"))
            if r.get("time_limit_min"):
                window += " · %d 分钟" % r["time_limit_min"]
            lines.append("| %s | %s | %s | %s | %s | %s | %s |" % (
                r["course"], r["name"], state_txt, window,
                "-" if r.get("attempts") is None else r["attempts"], score, r.get("finished_at") or "-"))
        return "\n".join(lines)

    if name == "moodle_course_files":
        cid = int(args["course_id"])
        data = moodle_call("core_course_get_contents", {"courseid": cid}, cfg=cfg)
        att = assign_attachments(cid, cfg=cfg)
        out = []
        for sec in data or []:
            sec_name = sec.get("name") or ("Section %s" % sec.get("section"))
            for mod in (sec.get("modules") or []):
                files = []
                for cnt in (mod.get("contents") or []):
                    if cnt.get("type") == "file":
                        files.append({
                            "filename": cnt.get("filename"),
                            "filesize": cnt.get("filesize"),
                            "modified": ts2s(cnt.get("timemodified")),
                            "url": with_token(cnt.get("fileurl"), cfg),
                        })
                if mod.get("modname") == "assign":
                    for f in att.get(mod.get("instance"), []):
                        item = dict(f)
                        item["url"] = with_token(item.get("url"), cfg)
                        files.append(item)
                out.append({
                    "section": sec_name,
                    "module": mod.get("name"),
                    "type": mod.get("modname"),
                    "instance": mod.get("instance"),
                    "url": mod.get("url"),
                    "files": files,
                })
        return json.dumps(out, ensure_ascii=False, indent=2)

    if name == "moodle_download_week":
        cid = int(args["course_id"])
        week_arg = args.get("week")
        dest_root = (args.get("dest_root") or "").strip()
        manifest = week_manifest(cid, week_arg, cfg=cfg)
        if not manifest:
            raise MoodleError("课程 %s 未找到周次 %s，可先用 moodle_course_files 查看现有周次。" % (cid, week_arg))

        if not dest_root:
            lines = ["# 待下载清单（未指定 dest_root，仅列举）", ""]
            for m in manifest:
                lines.append("## %s（%s）" % (m["label"], m["section"]))
                if not m["files"]:
                    lines.append("- 该周暂无可下载文件")
                for f in m["files"]:
                    lines.append("- %s ｜ %s B ｜ 来自 %s" % (f["filename"], f.get("filesize"), f.get("from")))
                lines.append("")
            return "\n".join(lines)

        report = []
        ok = skip = fail = 0
        for m in manifest:
            sub = os.path.join(dest_root, m["label"])
            os.makedirs(sub, exist_ok=True)
            report.append("## %s -> %s" % (m["label"], sub))
            if not m["files"]:
                report.append("- 该周暂无可下载文件")
            for f in m["files"]:
                dest = os.path.join(sub, f["filename"])
                expect = f.get("filesize")
                try:
                    if os.path.exists(dest) and expect and os.path.getsize(dest) == int(expect):
                        report.append("- SKIP %s（已存在且大小一致）" % f["filename"])
                        skip += 1
                        continue
                    size, ctype = fetch_to_file(f["url"], dest)
                    if expect and int(expect) != size:
                        report.append("- SIZE-MISMATCH %s ｜ 落地 %s B ｜ 期望 %s B" % (f["filename"], size, expect))
                        fail += 1
                    else:
                        report.append("- OK %s ｜ %s B ｜ %s" % (f["filename"], size, ctype))
                        ok += 1
                except Exception as exc:
                    fail += 1
                    report.append("- FAIL %s ｜ %s" % (f["filename"], exc))
            report.append("")
        report.append("合计：成功 %d，跳过 %d，失败 %d" % (ok, skip, fail))
        return "\n".join(report)

    if name == "moodle_submission_status":
        return submission_status_tool(args["cmid"], cfg=cfg)

    if name == "moodle_prepare_submission":
        return prepare_submission_tool(
            cmid=args["cmid"],
            files=args.get("files"),
            online_text=args.get("online_text"),
            mode=args.get("mode", "append"),
            cfg=cfg,
        )

    if name == "moodle_save_submission":
        return save_submission_tool(
            confirm_id=args["confirm_id"],
            cmid=args["cmid"],
            assign_name=args["assign_name"],
            mode=args["mode"],
            final_files=args["final_files"],
            removed_files=args["removed_files"],
            online_text_preview=args["online_text_preview"],
            drafts_mode=args["drafts_mode"],
            cfg=cfg,
        )

    if name == "moodle_prepare_final_submit":
        return prepare_final_submit_tool(args["cmid"], cfg=cfg)

    if name == "moodle_submit_for_grading":
        return submit_for_grading_tool(
            confirm_id=args["confirm_id"],
            cmid=args["cmid"],
            assign_name=args["assign_name"],
            final_files=args["final_files"],
            online_text_preview=args["online_text_preview"],
            drafts_mode=args["drafts_mode"],
            cfg=cfg,
        )

    raise MoodleError("未知工具：%s" % name)


# ---------------------------------------------------------------- JSON-RPC

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0", "id": mid,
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
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except MoodleError as exc:
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
            }
        except Exception as exc:
            log("tool %s 异常: %r" % (name, exc))
            return {
                "jsonrpc": "2.0", "id": mid,
                "result": {"content": [{"type": "text", "text": "内部错误: %s" % exc}], "isError": True},
            }

    if mid is None:
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found: %s" % method}}


def main():
    log("启动，配置：%s" % CONFIG_PATH)
    if token_is_missing(load_config().get("token")):
        log("未检测到可用 Token。调用 moodle_config_status 查看配置状态，"
            "调用 moodle_setup_guide 获取 Token 的分步引导。"
            " No usable token: call moodle_config_status, then moodle_setup_guide.")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            log("无法解析输入: %s" % line[:200])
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
