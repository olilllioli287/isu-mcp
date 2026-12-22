#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local fake Moodle HTTP server for testing submission flows (Python 3.9+)."""

import email.parser
import email.policy
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


DEFAULT_FUNCTIONS = [
    {"name": "core_webservice_get_site_info"},
    {"name": "core_enrol_get_users_courses"},
    {"name": "mod_assign_get_assignments"},
    {"name": "mod_assign_get_submission_status"},
    {"name": "mod_assign_save_submission"},
    {"name": "mod_assign_submit_for_grading"},
]


def parse_php_form(body_bytes):
    """Parse x-www-form-urlencoded body into (flat_dict, nested_dict)."""
    pairs = urllib.parse.parse_qsl(body_bytes.decode("utf-8", "replace"), keep_blank_values=True)
    flat = {}
    nested = {}
    for raw_k, val in pairs:
        flat[raw_k] = val
        # Split keys like plugindata[onlinetext_editor][text]
        parts = [p for p in re.split(r"[\[\]]+", raw_k) if p != ""]
        cur = nested
        for idx, p in enumerate(parts):
            if idx == len(parts) - 1:
                cur[p] = val
            else:
                if p not in cur or not isinstance(cur[p], dict):
                    cur[p] = {}
                cur = cur[p]
    return flat, nested


def parse_multipart(content_type, body_bytes):
    """Parse multipart/form-data into (fields_dict, files_list[(field, filename, data)])."""
    header = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % content_type).encode("utf-8")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header + body_bytes)
    fields = {}
    files = []
    if msg.is_multipart():
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            filename = part.get_param("filename", header="content-disposition")
            payload = part.get_payload(decode=True) or b""
            if filename is not None:
                files.append((name, filename, payload))
            elif name is not None:
                fields[name] = payload.decode("utf-8", "replace")
    return fields, files


class FakeMoodleState:
    """In-memory mutable state for the fake Moodle server."""

    def __init__(self, valid_token="fake_secret_token_32chars_123456"):
        self.lock = threading.Lock()
        self.valid_token = valid_token
        self.base_url = ""

        # site_info flags
        self.uploadfiles = 1
        self.downloadfiles = 1
        self.usermaxuploadfilesize = 10 * 1024 * 1024  # 10 MB
        self.functions = [dict(f) for f in DEFAULT_FUNCTIONS]

        # Courses & assignments
        self.courses = [
            {"id": 101, "shortname": "CS101", "fullname": "Computer Science 101", "visible": 1, "enddate": 0},
        ]
        # assign_id -> assignment metadata dict
        self.assignments = {}
        # assign_id -> submission state dict
        self.submissions = {}

        # Draft upload areas: itemid -> list of {filename, filepath, content}
        self._next_draft_id = 5000
        self.drafts = {}

        # Stored file contents for pluginfile download: (assign_id, filepath, filename) -> bytes
        self.stored_files = {}

        # Fault injection hooks
        self.inject_save_warnings = None       # list or dict
        self.inject_submit_warnings = None     # list or dict
        self.inject_save_http_status = None    # e.g. 403 or 429
        self.inject_upload_http_status = None  # e.g. 500
        self.inject_upload_error_json = None   # e.g. {"error": "...", "errorcode": "..."}
        self.inject_download_mode = {}         # filename -> "html" | "truncate" | "http500" | "json_error" | "http204" | "http302"
        self.custom_fileurls = {}              # (assign_id, filename) -> custom URL override
        self.inject_post_save_mismatch = False # drop/mutate a file after save
        self.inject_post_save_drop_last = False # drop last file after save
        self.inject_save_stay_draft = False    # keep status=draft even if submissiondrafts=0
        self.inject_submit_stay_draft = False

        # Recorded requests for assertions
        self.requests_log = []

    def add_assignment(
        self,
        assign_id,
        cmid,
        name,
        course_id=101,
        allowsubmissionsfromdate=0,
        duedate=0,
        cutoffdate=0,
        extensionduedate=0,
        teamsubmission=0,
        submissiondrafts=1,
        requiresubmissionstatement=0,
        submissionstatement="我聲明此作業為本人獨立完成。",
        file_enabled=True,
        onlinetext_enabled=True,
        max_files=5,
        max_size_bytes=5 * 1024 * 1024,
        filetypeslist="",
        wordlimit=0,
        status="new",
        canedit=True,
        locked=False,
        cansubmit=False,
        submissionsenabled=True,
        gradingstatus="notgraded",
        timemodified=0,
        existing_files=None,
        existing_online_text="",
        existing_online_format=1,
    ):
        """Register an assignment and its submission state."""
        configs = [
            {"plugin": "file", "subtype": "assignsubmission", "name": "enabled", "value": "1" if file_enabled else "0"},
            {"plugin": "file", "subtype": "assignsubmission", "name": "maxfilesubmissions", "value": str(max_files)},
            {"plugin": "file", "subtype": "assignsubmission", "name": "maxsubmissionsizebytes", "value": str(max_size_bytes)},
            {"plugin": "file", "subtype": "assignsubmission", "name": "filetypeslist", "value": filetypeslist},
            {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "enabled", "value": "1" if onlinetext_enabled else "0"},
            {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "wordlimitenabled", "value": "1" if wordlimit else "0"},
            {"plugin": "onlinetext", "subtype": "assignsubmission", "name": "wordlimit", "value": str(wordlimit)},
        ]
        self.assignments[assign_id] = {
            "id": assign_id,
            "cmid": cmid,
            "course": course_id,
            "name": name,
            "allowsubmissionsfromdate": allowsubmissionsfromdate,
            "duedate": duedate,
            "cutoffdate": cutoffdate,
            "teamsubmission": teamsubmission,
            "submissiondrafts": submissiondrafts,
            "requiresubmissionstatement": requiresubmissionstatement,
            "submissionstatement": submissionstatement,
            "configs": configs,
            "intro": "Assignment intro for %s" % name,
        }

        files_meta = []
        for ef in (existing_files or []):
            fp = ef.get("filepath") or "/"
            fn = ef["filename"]
            content = ef.get("content", b"dummy content")
            if isinstance(content, str):
                content = content.encode("utf-8")
            self.stored_files[(assign_id, fp, fn)] = content
            files_meta.append({
                "filepath": fp,
                "filename": fn,
                "filesize": len(content),
                "timemodified": ef.get("timemodified", timemodified or int(time.time())),
            })

        self.submissions[assign_id] = {
            "status": status,
            "canedit": canedit,
            "locked": locked,
            "cansubmit": cansubmit,
            "submissionsenabled": submissionsenabled,
            "gradingstatus": gradingstatus,
            "extensionduedate": extensionduedate,
            "timemodified": timemodified,
            "files": files_meta,
            "online_text": existing_online_text,
            "online_format": int(existing_online_format),
            "teamsubmission": bool(teamsubmission),
        }

    def _file_url(self, assign_id, filepath, filename):
        fp = filepath.strip("/")
        path_part = ("%s/%s" % (fp, filename)) if fp else filename
        encoded = urllib.parse.quote(path_part)
        return "%s/webservice/pluginfile.php/%d/assignsubmission_file/submission_files/1/%s" % (
            self.base_url, assign_id, encoded
        )

    def build_submission_status_response(self, assign_id):
        sub_state = self.submissions[assign_id]
        file_list = []
        for f in sub_state["files"]:
            custom_url = self.custom_fileurls.get((assign_id, f["filename"]))
            file_list.append({
                "filepath": f["filepath"],
                "filename": f["filename"],
                "filesize": f["filesize"],
                "timemodified": f["timemodified"],
                "fileurl": custom_url or self._file_url(assign_id, f["filepath"], f["filename"]),
            })
        plugins = [
            {
                "type": "file",
                "name": "File submissions",
                "fileareas": [{"area": "submission_files", "files": file_list}],
            },
            {
                "type": "onlinetext",
                "name": "Online text",
                "editorfields": [{
                    "name": "onlinetext",
                    "text": sub_state["online_text"],
                    "format": sub_state["online_format"],
                }],
            },
        ]
        sub_obj = {
            "id": assign_id * 10,
            "status": sub_state["status"],
            "timemodified": sub_state["timemodified"],
            "plugins": plugins,
        }
        lastattempt = {
            "canedit": sub_state["canedit"],
            "locked": sub_state["locked"],
            "cansubmit": sub_state["cansubmit"],
            "submissionsenabled": sub_state["submissionsenabled"],
            "gradingstatus": sub_state["gradingstatus"],
            "extensionduedate": sub_state["extensionduedate"],
        }
        if sub_state["teamsubmission"]:
            lastattempt["teamsubmission"] = sub_obj
        else:
            lastattempt["submission"] = sub_obj
        return {"lastattempt": lastattempt, "warnings": []}


def _make_handler(state):
    class FakeMoodleHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, obj, status=200):
            payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _send_bytes(self, data, content_type="application/octet-stream", status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            ctype = self.headers.get("Content-Type") or ""

            if parsed.path == "/webservice/rest/server.php":
                self._handle_rest(body)
            elif parsed.path == "/webservice/upload.php":
                self._handle_upload(ctype, body)
            else:
                self._send_json({"error": "unknown endpoint: %s" % parsed.path}, status=404)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/webservice/pluginfile.php/"):
                self._handle_pluginfile(parsed)
            else:
                self._send_bytes(b"Not Found", content_type="text/plain", status=404)

        def _handle_rest(self, body):
            flat, nested = parse_php_form(body)
            wsfunction = flat.get("wsfunction", "")
            with state.lock:
                state.requests_log.append({
                    "endpoint": "/webservice/rest/server.php",
                    "wsfunction": wsfunction,
                    "flat": dict(flat),
                    "nested": nested,
                })

                # REST strictly requires wstoken (not token)
                if flat.get("wstoken") != state.valid_token:
                    self._send_json({
                        "exception": "moodle_exception",
                        "errorcode": "invalidtoken",
                        "message": "Invalid token - token not found (REST requires wstoken)",
                    })
                    return

                if wsfunction == "core_webservice_get_site_info":
                    self._send_json({
                        "sitename": "Fake ISU Moodle",
                        "username": "student01",
                        "userid": 42,
                        "release": "4.3 (Fake)",
                        "uploadfiles": state.uploadfiles,
                        "downloadfiles": state.downloadfiles,
                        "usermaxuploadfilesize": state.usermaxuploadfilesize,
                        "functions": state.functions,
                    })
                    return

                if wsfunction == "core_enrol_get_users_courses":
                    self._send_json(state.courses)
                    return

                if wsfunction == "mod_assign_get_assignments":
                    courses_out = []
                    for c in state.courses:
                        assigns = [a for a in state.assignments.values() if a["course"] == c["id"]]
                        courses_out.append({
                            "id": c["id"],
                            "fullname": c["fullname"],
                            "shortname": c["shortname"],
                            "assignments": assigns,
                        })
                    self._send_json({"courses": courses_out, "warnings": []})
                    return

                if wsfunction == "tool_mobile_call_external_functions" and getattr(state, "bulk_enabled", True):
                    # Like Moodle: stop after the first failing sub-call.
                    responses = []
                    for i in range(50):
                        if "requests[%d][function]" % i not in flat:
                            break
                        assign_id = json.loads(flat["requests[%d][arguments]" % i])["assignid"]
                        if assign_id not in state.submissions:
                            responses.append({"error": True, "exception": json.dumps({"errorcode": "invalidrecord"})})
                            break
                        responses.append({"error": False, "data": json.dumps(
                            state.build_submission_status_response(assign_id))})
                    self._send_json({"responses": responses})
                    return

                if wsfunction == "mod_assign_get_submission_status":
                    assign_id = int(flat.get("assignid", 0))
                    if assign_id not in state.submissions:
                        self._send_json({
                            "exception": "dml_missing_record_exception",
                            "errorcode": "invalidrecord",
                            "message": "Assignment not found",
                        })
                        return
                    self._send_json(state.build_submission_status_response(assign_id))
                    return

                if wsfunction == "mod_assign_save_submission":
                    if state.inject_save_http_status:
                        code = state.inject_save_http_status
                        self._send_bytes(b"Error", content_type="text/plain", status=code)
                        return
                    if state.inject_save_warnings is not None:
                        self._send_json(state.inject_save_warnings)
                        return

                    # Strictly validate Moodle real parameter names (4.4 #9)
                    if "assignid" in flat or "assignmentid" not in flat:
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Invalid parameter value detected: assignmentid is required (not assignid)",
                        })
                        return
                    allowed_top = {"wstoken", "wsfunction", "moodlewsrestformat", "assignmentid", "plugindata"}
                    unknown_top = set(nested.keys()) - allowed_top
                    if unknown_top:
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Unexpected parameter(s): %s" % ", ".join(sorted(unknown_top)),
                        })
                        return
                    try:
                        assign_id = int(flat["assignmentid"])
                    except (TypeError, ValueError):
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Invalid assignmentid",
                        })
                        return

                    plugindata = nested.get("plugindata")
                    if plugindata is None:
                        plugindata = {}
                    elif not isinstance(plugindata, dict):
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "plugindata must be an object",
                        })
                        return

                    allowed_pd_keys = {"files_filemanager", "onlinetext_editor"}
                    unknown_pd = set(plugindata.keys()) - allowed_pd_keys
                    if unknown_pd:
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Invalid plugindata parameter(s): %s" % ", ".join(sorted(unknown_pd)),
                        })
                        return

                    if "files_filemanager" in plugindata:
                        if isinstance(plugindata["files_filemanager"], dict):
                            self._send_json({
                                "exception": "invalid_parameter_exception",
                                "errorcode": "invalidparameter",
                                "message": "plugindata[files_filemanager] must be an integer itemid",
                            })
                            return
                        try:
                            int(plugindata["files_filemanager"])
                        except (TypeError, ValueError):
                            self._send_json({
                                "exception": "invalid_parameter_exception",
                                "errorcode": "invalidparameter",
                                "message": "plugindata[files_filemanager] must be an integer",
                            })
                            return

                    if "onlinetext_editor" in plugindata:
                        ot = plugindata["onlinetext_editor"]
                        if not isinstance(ot, dict) or set(ot.keys()) != {"text", "format", "itemid"}:
                            self._send_json({
                                "exception": "invalid_parameter_exception",
                                "errorcode": "invalidparameter",
                                "message": "plugindata[onlinetext_editor] must contain exactly text, format, itemid",
                            })
                            return
                        try:
                            int(ot["format"])
                            int(ot["itemid"])
                        except (TypeError, ValueError):
                            self._send_json({
                                "exception": "invalid_parameter_exception",
                                "errorcode": "invalidparameter",
                                "message": "onlinetext_editor format and itemid must be integers",
                            })
                            return

                    if assign_id not in state.submissions:
                        self._send_json({"errorcode": "invalidrecord", "message": "Assignment not found"})
                        return
                    assign = state.assignments[assign_id]
                    sub_state = state.submissions[assign_id]

                    if "files_filemanager" in plugindata:
                        draft_id = int(plugindata["files_filemanager"])
                        draft_items = state.drafts.get(draft_id, [])
                        new_files = []
                        for item in draft_items:
                            fp = item["filepath"]
                            fn = item["filename"]
                            content = item["content"]
                            state.stored_files[(assign_id, fp, fn)] = content
                            new_files.append({
                                "filepath": fp,
                                "filename": fn,
                                "filesize": len(content),
                                "timemodified": int(time.time()),
                            })
                        if state.inject_post_save_mismatch and new_files:
                            # Mutate stored filesize to trigger post-save mismatch check
                            new_files[0]["filesize"] += 99
                        if state.inject_post_save_drop_last and len(new_files) > 1:
                            new_files.pop()
                        sub_state["files"] = new_files

                    if "onlinetext_editor" in plugindata and isinstance(plugindata["onlinetext_editor"], dict):
                        sub_state["online_text"] = plugindata["onlinetext_editor"].get("text", "")
                        sub_state["online_format"] = int(plugindata["onlinetext_editor"].get("format", 1))
                    else:
                        # Simulate Moodle clearing onlinetext if onlinetext_editor is omitted
                        sub_state["online_text"] = ""

                    sub_state["timemodified"] = int(sub_state["timemodified"]) + 1
                    if assign["submissiondrafts"] or state.inject_save_stay_draft:
                        sub_state["status"] = "draft"
                        sub_state["cansubmit"] = True
                    else:
                        sub_state["status"] = "submitted"
                        sub_state["cansubmit"] = False

                    self._send_json([])
                    return

                if wsfunction == "mod_assign_submit_for_grading":
                    if state.inject_submit_warnings is not None:
                        self._send_json(state.inject_submit_warnings)
                        return
                    if "assignid" in flat or "assignmentid" not in flat or "acceptsubmissionstatement" not in flat:
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Invalid parameter value detected: assignmentid and acceptsubmissionstatement are required",
                        })
                        return
                    try:
                        assign_id = int(flat["assignmentid"])
                    except (TypeError, ValueError):
                        self._send_json({
                            "exception": "invalid_parameter_exception",
                            "errorcode": "invalidparameter",
                            "message": "Invalid assignmentid",
                        })
                        return
                    if flat.get("acceptsubmissionstatement") != "1":
                        self._send_json({
                            "errorcode": "submissionstatementnotaccepted",
                            "message": "acceptsubmissionstatement must be 1",
                        })
                        return
                    if assign_id not in state.submissions:
                        self._send_json({"errorcode": "invalidrecord", "message": "Assignment not found"})
                        return
                    sub_state = state.submissions[assign_id]
                    sub_state["timemodified"] = int(sub_state["timemodified"]) + 1
                    if not state.inject_submit_stay_draft:
                        sub_state["status"] = "submitted"
                        sub_state["canedit"] = False
                        sub_state["cansubmit"] = False
                    self._send_json([])
                    return

                self._send_json({"errorcode": "invalidfunction", "message": "Unknown function: %s" % wsfunction})

        def _handle_upload(self, content_type, body):
            fields, files = parse_multipart(content_type, body)
            with state.lock:
                state.requests_log.append({
                    "endpoint": "/webservice/upload.php",
                    "fields": dict(fields),
                    "filenames": [f[1] for f in files],
                })
                if state.inject_upload_http_status:
                    self._send_bytes(b"Upload error", content_type="text/plain", status=state.inject_upload_http_status)
                    return
                if state.inject_upload_error_json is not None:
                    self._send_json(state.inject_upload_error_json)
                    return

                # upload.php strictly requires `token` field (NOT `wstoken`)
                if "wstoken" in fields or fields.get("token") != state.valid_token:
                    self._send_json({"error": "Invalid token (upload.php requires token field, not wstoken)"})
                    return
                if fields.get("filearea") != "draft":
                    self._send_json({"error": "filearea must be draft"})
                    return

                itemid = int(fields.get("itemid") or 0)
                if itemid == 0:
                    state._next_draft_id += 1
                    itemid = state._next_draft_id
                    state.drafts[itemid] = []
                elif itemid not in state.drafts:
                    state.drafts[itemid] = []

                filepath = fields.get("filepath") or "/"
                resp = []
                for _field_name, filename, data in files:
                    state.drafts[itemid].append({
                        "filename": filename,
                        "filepath": filepath,
                        "content": data,
                    })
                    resp.append({
                        "itemid": itemid,
                        "filename": filename,
                        "filepath": filepath,
                        "filesize": len(data),
                    })
                self._send_json(resp)

        def _handle_pluginfile(self, parsed):
            qs = urllib.parse.parse_qs(parsed.query)
            tok = (qs.get("token") or [""])[0]
            with state.lock:
                state.requests_log.append({
                    "endpoint": "/webservice/pluginfile.php",
                    "path": parsed.path,
                    "has_token": bool(tok),
                })
                if tok != state.valid_token:
                    self._send_bytes(b"<html><body>Login required</body></html>", content_type="text/html; charset=utf-8", status=200)
                    return

                # Path format: /webservice/pluginfile.php/<assign_id>/assignsubmission_file/submission_files/1/<path...>
                rel = parsed.path[len("/webservice/pluginfile.php/"):]
                parts = rel.split("/", 4)
                if len(parts) < 5:
                    self._send_bytes(b"Not found", content_type="text/plain", status=404)
                    return
                assign_id = int(parts[0])
                tail = urllib.parse.unquote(parts[4])
                if "/" in tail:
                    sub_dir, filename = tail.rsplit("/", 1)
                    filepath = "/" + sub_dir.strip("/") + "/"
                else:
                    filepath = "/"
                    filename = tail

                mode = state.inject_download_mode.get(filename)
                if mode == "html":
                    self._send_bytes(b"<html><body>Session expired login page</body></html>", content_type="text/html; charset=utf-8", status=200)
                    return
                if mode == "json_error":
                    self._send_json({
                        "exception": "moodle_exception",
                        "errorcode": "nopermissions",
                        "message": "Sorry, you do not have permission to download this file",
                    }, status=200)
                    return
                if mode == "http204":
                    self._send_bytes(b"", content_type="application/octet-stream", status=204)
                    return
                if mode == "http302":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example.com/login")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode == "http500":
                    self._send_bytes(b"Internal Server Error", content_type="text/plain", status=500)
                    return

                content = state.stored_files.get((assign_id, filepath, filename))
                if content is None:
                    self._send_bytes(b"File not found", content_type="text/plain", status=404)
                    return
                if mode == "truncate":
                    content = content[: max(0, len(content) - 3)]
                lower_fn = filename.lower()
                if lower_fn.endswith(".html") or lower_fn.endswith(".htm"):
                    ctype_out = "text/html; charset=utf-8"
                else:
                    ctype_out = "application/octet-stream"
                self._send_bytes(content, content_type=ctype_out, status=200)

    return FakeMoodleHandler


class FakeMoodleServer:
    """Wrapper managing ThreadingHTTPServer on a random localhost port."""

    def __init__(self, valid_token="fake_secret_token_32chars_123456"):
        self.state = FakeMoodleState(valid_token=valid_token)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        host, port = self.httpd.server_address
        self.url = "http://%s:%d" % (host, port)
        self.state.base_url = self.url
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=5)
