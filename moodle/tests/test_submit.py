#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive unittest suite for Moodle MCP assignment submission."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(TESTS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

import server  # noqa: E402
from fake_moodle import FakeMoodleServer  # noqa: E402


FAKE_TOKEN = "secret_test_token_32chars_abcdef"


class SubmissionTestBase(unittest.TestCase):
    def setUp(self):
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("MOODLE_URL", "MOODLE_TOKEN", "MOODLE_MCP_TEST_ALLOW_DIR")
        }
        self._orig_cf = server._cf_requests
        self._orig_config_path = server.CONFIG_PATH
        self._orig_call_delay = server.CALL_DELAY_SECONDS
        server._cf_requests = None
        server.CALL_DELAY_SECONDS = 0
        server._CONFIRMATIONS.clear()

        self.srv = FakeMoodleServer(valid_token=FAKE_TOKEN).start()
        self.allow_dir = os.path.realpath(tempfile.mkdtemp(prefix="moodle_mcp_allow_"))
        self.outside_dir = os.path.realpath(tempfile.mkdtemp(prefix="moodle_mcp_outside_"))
        # Point CONFIG_PATH to a non-existent temp file so local config.json never interferes
        server.CONFIG_PATH = os.path.join(self.outside_dir, "nonexistent_config.json")

        os.environ["MOODLE_URL"] = self.srv.url
        os.environ["MOODLE_TOKEN"] = FAKE_TOKEN
        os.environ.pop("MOODLE_MCP_TEST_ALLOW_DIR", None)
        self._allow_patcher = mock.patch.object(server, "_raw_allowed_dirs", return_value=[self.allow_dir])
        self._allow_patcher.start()

        self.now = int(time.time())

    def tearDown(self):
        self._allow_patcher.stop()
        self.srv.stop()
        server._cf_requests = self._orig_cf
        server.CONFIG_PATH = self._orig_config_path
        server.CALL_DELAY_SECONDS = self._orig_call_delay
        server._CONFIRMATIONS.clear()
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.allow_dir, ignore_errors=True)
        shutil.rmtree(self.outside_dir, ignore_errors=True)

    def _make_file(self, filename, content=b"hello world", directory=None):
        base = directory or self.allow_dir
        path = os.path.join(base, filename)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if isinstance(content, str):
            content = content.encode("utf-8")
        with open(path, "wb") as fh:
            fh.write(content)
        return path

    def _call(self, name, args):
        raw = server.call_tool(name, args)
        return json.loads(raw)


class TestConfigAndReadOnly(SubmissionTestBase):
    def test_load_config_env_priority_and_no_default_url(self):
        cfg_file = os.path.join(self.outside_dir, "config.json")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump({"url": "https://disk.example.edu", "token": "disk_token"}, fh)
        server.CONFIG_PATH = cfg_file

        # Environment variables override config.json
        cfg = server.load_config()
        self.assertEqual(cfg["url"], self.srv.url)
        self.assertEqual(cfg["token"], FAKE_TOKEN)

        # Without MOODLE_URL env and without config.json -> load_config returns empty url (no sfu default),
        # and actual HTTP helpers raise MoodleError when called (4.4 #5).
        os.environ.pop("MOODLE_URL", None)
        server.CONFIG_PATH = os.path.join(self.outside_dir, "missing.json")
        cfg_empty = server.load_config()
        self.assertEqual(cfg_empty["url"], "")
        self.assertNotIn("sfu", cfg_empty["url"].lower())
        with self.assertRaises(server.MoodleError) as ctx:
            server.moodle_call("core_webservice_get_site_info", cfg=cfg_empty)
        self.assertNotIn("sfu", str(ctx.exception).lower())

    def test_pending_assignments_includes_cmid(self):
        self.srv.state.add_assignment(
            assign_id=10, cmid=2010, name="HW1",
            duedate=self.now + 86400, status="new",
        )
        items = self._call("moodle_pending_assignments", {"ahead_days": 14})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["cmid"], 2010)
        self.assertEqual(items[0]["name"], "HW1")

    def test_submission_status_readonly_cmid_only_and_extension_and_filetypes(self):
        self.srv.state.add_assignment(
            assign_id=11, cmid=2011, name="HW Status",
            duedate=self.now - 3600,
            extensionduedate=self.now + 7200,
            max_size_bytes=0,  # fallback to site_info usermaxuploadfilesize
            filetypeslist="document, .py",
            wordlimit=500,
            status="draft",
            existing_files=[{"filename": "old.pdf", "filepath": "/sub/", "content": b"pdfdata"}],
            existing_online_text="<p>existing note</p>",
        )
        st = self._call("moodle_submission_status", {"cmid": 2011})
        self.assertNotIn("confirm_id", st)
        self.assertEqual(st["cmid"], 2011)
        self.assertEqual(st["assign_id"], 11)
        self.assertEqual(st["effective_duedate"], self.now + 7200)
        self.assertEqual(st["max_size_bytes"], self.srv.state.usermaxuploadfilesize)
        self.assertIn(".pdf", st["accepted_extensions"])
        self.assertIn(".docx", st["accepted_extensions"])
        self.assertIn(".py", st["accepted_extensions"])
        self.assertEqual(st["wordlimit"], 500)
        self.assertEqual(st["submitted_files"][0]["filepath"], "/sub/")
        self.assertEqual(len(server._CONFIRMATIONS), 0)

        # Must reject assign_id passed as cmid
        with self.assertRaises(server.MoodleError):
            self._call("moodle_submission_status", {"cmid": 11})


class TestCapabilityGates(SubmissionTestBase):
    def test_missing_uploadfiles_blocks_writes_but_allows_readonly(self):
        self.srv.state.add_assignment(assign_id=20, cmid=2020, name="HW Cap", status="new", canedit=True)
        self.srv.state.uploadfiles = 0
        f1 = self._make_file("a.txt", b"data")

        # Readonly still works
        st = self._call("moodle_submission_status", {"cmid": 2020})
        self.assertEqual(st["assign_name"], "HW Cap")

        # Write tools blocked with "學校沒有開放"
        with self.assertRaises(server.MoodleError) as ctx:
            self._call("moodle_prepare_submission", {"cmid": 2020, "files": [f1], "mode": "append"})
        self.assertIn("學校沒有開放", str(ctx.exception))

        with self.assertRaises(server.MoodleError) as ctx2:
            self._call("moodle_prepare_final_submit", {"cmid": 2020})
        self.assertIn("學校沒有開放", str(ctx2.exception))

    def test_missing_downloadfiles_or_function_blocks_writes(self):
        self.srv.state.add_assignment(assign_id=21, cmid=2021, name="HW Cap2", status="new", canedit=True)
        f1 = self._make_file("a.txt", b"data")

        self.srv.state.downloadfiles = 0
        with self.assertRaises(server.MoodleError) as ctx:
            self._call("moodle_prepare_submission", {"cmid": 2021, "files": [f1]})
        self.assertIn("學校沒有開放", str(ctx.exception))

        self.srv.state.downloadfiles = 1
        self.srv.state.functions = [
            f for f in self.srv.state.functions if f["name"] != "mod_assign_save_submission"
        ]
        with self.assertRaises(server.MoodleError) as ctx2:
            self._call("moodle_prepare_submission", {"cmid": 2021, "files": [f1]})
        self.assertIn("學校沒有開放", str(ctx2.exception))


class TestStatusMatrix(SubmissionTestBase):
    """Covers every cell of the 10-row x 3-column matrix in SPEC section 7."""

    def _run_save(self, cmid, files, mode, online_text=None):
        prep_args = {"cmid": cmid, "files": files, "mode": mode}
        if online_text is not None:
            prep_args["online_text"] = online_text
        prep = self._call("moodle_prepare_submission", prep_args)
        saved = self._call("moodle_save_submission", {
            "confirm_id": prep["confirm_id"],
            "cmid": prep["cmid"],
            "assign_name": prep["assign_name"],
            "mode": prep["mode"],
            "final_files": prep["final_files"],
            "removed_files": prep["removed_files"],
            "online_text_preview": prep["online_text_preview"],
            "drafts_mode": prep["drafts_mode"],
        })
        return prep, saved

    def _run_final_submit(self, cmid):
        prep = self._call("moodle_prepare_final_submit", {"cmid": cmid})
        res = self._call("moodle_submit_for_grading", {
            "confirm_id": prep["confirm_id"],
            "cmid": prep["cmid"],
            "assign_name": prep["assign_name"],
            "final_files": prep["final_files"],
            "online_text_preview": prep["online_text_preview"],
            "drafts_mode": prep["drafts_mode"],
        })
        return prep, res

    # Row 1: 尚未開放 -> append 拒絕 / replace 拒絕 / final submit 拒絕
    def test_matrix_01_not_yet_open(self):
        self.srv.state.add_assignment(
            assign_id=101, cmid=3001, name="NotOpen",
            allowsubmissionsfromdate=self.now + 3600,
            duedate=self.now + 86400, status="new", canedit=True,
        )
        f1 = self._make_file("a.txt", b"abc")
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3001, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3001, "files": [f1], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3001})

    # Row 2: 未繳交 (drafts=1) -> append 只留新檔 / replace 只留新檔 / final submit 拒絕
    def test_matrix_02_unsubmitted_drafts1(self):
        self.srv.state.add_assignment(
            assign_id=102, cmid=3002, name="NewAssignA",
            submissiondrafts=1, status="new", canedit=True, cansubmit=False,
        )
        self.srv.state.add_assignment(
            assign_id=103, cmid=3003, name="NewAssignB",
            submissiondrafts=1, status="new", canedit=True, cansubmit=False,
        )
        f1 = self._make_file("new1.pdf", b"pdf1")
        f2 = self._make_file("new2.pdf", b"pdf2")

        # final submit rejected (no content / not draft)
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3002})

        # append -> only new file
        prep_a, saved_a = self._run_save(3002, [f1], "append")
        self.assertEqual(prep_a["final_files"], ["new1.pdf"])
        self.assertTrue(saved_a["verified"])
        self.assertEqual([f["filename"] for f in saved_a["saved_files"]], ["new1.pdf"])

        # replace -> only new file
        prep_r, saved_r = self._run_save(3003, [f2], "replace")
        self.assertEqual(prep_r["final_files"], ["new2.pdf"])
        self.assertTrue(saved_r["verified"])
        self.assertEqual([f["filename"] for f in saved_r["saved_files"]], ["new2.pdf"])

    # Row 3: 草稿（已有檔） -> append 舊+新 / replace 只留新(有預警) / final submit 送出已存內容
    def test_matrix_03_draft_with_files(self):
        self.srv.state.add_assignment(
            assign_id=104, cmid=3004, name="DraftAppend",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            existing_files=[{"filename": "old.pdf", "filepath": "/dir1/", "content": b"oldbytes"}],
        )
        self.srv.state.add_assignment(
            assign_id=105, cmid=3005, name="DraftReplace",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            existing_files=[{"filename": "old.pdf", "filepath": "/", "content": b"oldbytes"}],
        )
        f_new = self._make_file("new.pdf", b"newbytes")

        # append -> keeps old (with original filepath) + new
        prep_a, saved_a = self._run_save(3004, [f_new], "append")
        self.assertEqual(prep_a["final_files"], ["/dir1/old.pdf", "new.pdf"])
        self.assertEqual(prep_a["removed_files"], [])
        self.assertTrue(saved_a["verified"])
        saved_map = {f["filename"]: f["filepath"] for f in saved_a["saved_files"]}
        self.assertEqual(saved_map, {"old.pdf": "/dir1/", "new.pdf": "/"})

        # final submit on 3004 -> succeeds & transitions to submitted
        prep_f, res_f = self._run_final_submit(3004)
        self.assertIn("送出後不能再改", prep_f["warning"])
        self.assertTrue(res_f["verified"])
        self.assertEqual(res_f["status"], "submitted")

        # replace on 3005 -> only new file + warning listing removed files
        prep_r, saved_r = self._run_save(3005, [f_new], "replace")
        self.assertEqual(prep_r["removed_files"], ["old.pdf"])
        self.assertTrue(any("移除" in w and "old.pdf" in w for w in prep_r["warnings"]))
        self.assertTrue(saved_r["verified"])
        self.assertEqual([f["filename"] for f in saved_r["saved_files"]], ["new.pdf"])

    # Row 4: drafts=0，已交但 canedit=true -> append 舊+新(預覽寫明等於送出) / replace 只留新 / final submit 拒絕
    def test_matrix_04_drafts0_canedit_true(self):
        self.srv.state.add_assignment(
            assign_id=106, cmid=3006, name="NoDraftAppend",
            submissiondrafts=0, requiresubmissionstatement=0,
            status="submitted", canedit=True, cansubmit=False,
            existing_files=[{"filename": "v1.pdf", "content": b"v1"}],
        )
        self.srv.state.add_assignment(
            assign_id=107, cmid=3007, name="NoDraftReplace",
            submissiondrafts=0, requiresubmissionstatement=0,
            status="submitted", canedit=True, cansubmit=False,
            existing_files=[{"filename": "v1.pdf", "content": b"v1"}],
        )
        f_v2 = self._make_file("v2.pdf", b"v2data")

        # final submit rejected
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3006})

        # append -> warning says 儲存就等於送出
        prep_a, saved_a = self._run_save(3006, [f_v2], "append")
        self.assertTrue(any("儲存就等於送出" in w for w in prep_a["warnings"]))
        self.assertTrue(saved_a["verified"])
        self.assertEqual(saved_a["status"], "submitted")
        self.assertEqual([f["filename"] for f in saved_a["saved_files"]], ["v1.pdf", "v2.pdf"])

        # replace -> warning says 儲存就等於送出 & 移除
        prep_r, saved_r = self._run_save(3007, [f_v2], "replace")
        self.assertTrue(any("儲存就等於送出" in w for w in prep_r["warnings"]))
        self.assertTrue(any("移除" in w for w in prep_r["warnings"]))
        self.assertTrue(saved_r["verified"])
        self.assertEqual([f["filename"] for f in saved_r["saved_files"]], ["v2.pdf"])

    # Row 5: drafts=0 且需要聲明 -> 全部拒絕
    def test_matrix_05_drafts0_requires_statement(self):
        self.srv.state.add_assignment(
            assign_id=108, cmid=3008, name="NoDraftStmt",
            submissiondrafts=0, requiresubmissionstatement=1,
            status="new", canedit=True, cansubmit=False,
        )
        f1 = self._make_file("s.pdf", b"stmt")
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3008, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3008, "files": [f1], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3008})

    # Row 6: reopened -> 依 canedit 判斷 / final submit 同草稿
    def test_matrix_06_reopened(self):
        self.srv.state.add_assignment(
            assign_id=109, cmid=3009, name="ReopenedEditable",
            submissiondrafts=1, status="reopened", canedit=True, cansubmit=True,
            existing_files=[{"filename": "r1.pdf", "content": b"r1"}],
        )
        self.srv.state.add_assignment(
            assign_id=110, cmid=3010, name="ReopenedReplace",
            submissiondrafts=1, status="reopened", canedit=True, cansubmit=True,
            existing_files=[{"filename": "r1.pdf", "content": b"r1"}],
        )
        self.srv.state.add_assignment(
            assign_id=111, cmid=3011, name="ReopenedNotEditable",
            submissiondrafts=1, status="reopened", canedit=False, cansubmit=False,
        )
        f2 = self._make_file("r2.pdf", b"r2")

        # canedit=True append + final submit
        _, saved_a = self._run_save(3009, [f2], "append")
        self.assertTrue(saved_a["verified"])
        _, res_f = self._run_final_submit(3009)
        self.assertTrue(res_f["verified"])
        self.assertEqual(res_f["status"], "submitted")

        # canedit=True replace
        _, saved_r = self._run_save(3010, [f2], "replace")
        self.assertTrue(saved_r["verified"])
        self.assertEqual([f["filename"] for f in saved_r["saved_files"]], ["r2.pdf"])

        # canedit=False -> all rejected
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3011, "files": [f2], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3011, "files": [f2], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3011})

    # Row 7: locked 或已送出評分 (canedit=false) -> 全部拒絕，舊檔不動
    def test_matrix_07_locked_or_submitted(self):
        self.srv.state.add_assignment(
            assign_id=112, cmid=3012, name="LockedAssign",
            submissiondrafts=1, status="draft", canedit=False, locked=True, cansubmit=False,
            existing_files=[{"filename": "keep.pdf", "content": b"keep"}],
        )
        f1 = self._make_file("x.pdf", b"x")
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3012, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3012, "files": [f1], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3012})
        # Existing file untouched
        self.assertEqual([f["filename"] for f in self.srv.state.submissions[112]["files"]], ["keep.pdf"])

    # Row 8: 已評分 -> save 依 canedit；final submit 一律拒絕
    def test_matrix_08_graded(self):
        self.srv.state.add_assignment(
            assign_id=113, cmid=3013, name="GradedNoEdit",
            submissiondrafts=1, status="submitted", canedit=False, cansubmit=False,
            gradingstatus="graded",
        )
        self.srv.state.add_assignment(
            assign_id=114, cmid=3014, name="GradedCanEdit",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            gradingstatus="graded",
            existing_files=[{"filename": "g1.pdf", "content": b"g1"}],
        )
        f2 = self._make_file("g2.pdf", b"g2")

        # canedit=False -> save rejected, final submit rejected
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3013, "files": [f2], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3013, "files": [f2], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3013})

        # canedit=True -> save allowed, final submit still rejected because graded
        _, saved = self._run_save(3014, [f2], "append")
        self.assertTrue(saved["verified"])
        _, saved_r = self._run_save(3014, [f2], "replace")
        self.assertTrue(saved_r["verified"])
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3014})

    # Row 9: 已過關閉時間 -> 全部拒絕（依 4.4 #8 以 canedit / submissionsenabled 為準）
    def test_matrix_09_past_cutoff(self):
        self.srv.state.add_assignment(
            assign_id=115, cmid=3015, name="PastCutoff",
            duedate=self.now - 7200, cutoffdate=self.now - 3600,
            status="draft", canedit=False, cansubmit=False, submissionsenabled=False,
            existing_files=[{"filename": "a.pdf", "content": b"a"}],
        )
        f1 = self._make_file("b.pdf", b"b")
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3015, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3015, "files": [f1], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3015})

    # Row 10: 小組作業 -> 全部拒絕
    def test_matrix_10_team_submission(self):
        self.srv.state.add_assignment(
            assign_id=116, cmid=3016, name="TeamHW",
            teamsubmission=1, status="draft", canedit=True, cansubmit=True,
            existing_files=[{"filename": "t.pdf", "content": b"t"}],
        )
        f1 = self._make_file("t2.pdf", b"t2")
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3016, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 3016, "files": [f1], "mode": "replace"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_final_submit", {"cmid": 3016})


class TestEdgeCasesAndSecurity(SubmissionTestBase):
    def test_extension_allows_submission_past_original_cutoff(self):
        self.srv.state.add_assignment(
            assign_id=201, cmid=4001, name="ExtendedHW",
            duedate=self.now - 7200,
            cutoffdate=self.now - 3600,
            extensionduedate=self.now + 3600,
            status="new", canedit=True,
        )
        f1 = self._make_file("ext.pdf", b"ext")
        prep = self._call("moodle_prepare_submission", {"cmid": 4001, "files": [f1], "mode": "append"})
        self.assertFalse(prep["overdue"])
        saved = self._call("moodle_save_submission", {
            "confirm_id": prep["confirm_id"],
            "cmid": prep["cmid"],
            "assign_name": prep["assign_name"],
            "mode": prep["mode"],
            "final_files": prep["final_files"],
            "removed_files": prep["removed_files"],
            "online_text_preview": prep["online_text_preview"],
            "drafts_mode": prep["drafts_mode"],
        })
        self.assertTrue(saved["verified"])

    def test_confirmation_expired_reused_wrong_kind_invalidated(self):
        self.srv.state.add_assignment(
            assign_id=202, cmid=4002, name="ConfirmHW",
            status="draft", canedit=True, cansubmit=True,
            existing_files=[{"filename": "old.txt", "content": b"old"}],
        )
        f1 = self._make_file("f1.txt", b"1")
        f2 = self._make_file("f2.txt", b"2")

        # 1) Invalidated by new prepare on same assignment
        p1 = self._call("moodle_prepare_submission", {"cmid": 4002, "files": [f1], "mode": "append"})
        p2 = self._call("moodle_prepare_submission", {"cmid": 4002, "files": [f2], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx:
            self._call("moodle_save_submission", {
                "confirm_id": p1["confirm_id"], "cmid": p1["cmid"],
                "assign_name": p1["assign_name"], "mode": p1["mode"],
                "final_files": p1["final_files"], "removed_files": p1["removed_files"],
                "online_text_preview": p1["online_text_preview"], "drafts_mode": p1["drafts_mode"],
            })
        self.assertIn("作廢", str(ctx.exception))

        # 2) Wrong kind (save confirm_id passed to submit_for_grading)
        with self.assertRaises(server.MoodleError) as ctx_kind:
            self._call("moodle_submit_for_grading", {
                "confirm_id": p2["confirm_id"], "cmid": 4002,
                "assign_name": "ConfirmHW", "final_files": ["old.txt"],
                "online_text_preview": "", "drafts_mode": "draft",
            })
        self.assertIn("種類", str(ctx_kind.exception))

        # 3) Expired confirmation
        server._CONFIRMATIONS[p2["confirm_id"]]["expires_at"] = time.time() - 10
        with self.assertRaises(server.MoodleError) as ctx_exp:
            self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": p2["cmid"],
                "assign_name": p2["assign_name"], "mode": p2["mode"],
                "final_files": p2["final_files"], "removed_files": p2["removed_files"],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })
        self.assertIn("過期", str(ctx_exp.exception))

        # 4) Reused confirmation (succeeds once, fails second time)
        p3 = self._call("moodle_prepare_submission", {"cmid": 4002, "files": [f1], "mode": "append"})
        res = self._call("moodle_save_submission", {
            "confirm_id": p3["confirm_id"], "cmid": p3["cmid"],
            "assign_name": p3["assign_name"], "mode": p3["mode"],
            "final_files": p3["final_files"], "removed_files": p3["removed_files"],
            "online_text_preview": p3["online_text_preview"], "drafts_mode": p3["drafts_mode"],
        })
        self.assertTrue(res["verified"])
        with self.assertRaises(server.MoodleError) as ctx_reuse:
            self._call("moodle_save_submission", {
                "confirm_id": p3["confirm_id"], "cmid": p3["cmid"],
                "assign_name": p3["assign_name"], "mode": p3["mode"],
                "final_files": p3["final_files"], "removed_files": p3["removed_files"],
                "online_text_preview": p3["online_text_preview"], "drafts_mode": p3["drafts_mode"],
            })
        self.assertIn("已使用", str(ctx_reuse.exception))

        # 5) Wrong kind (submit confirm_id passed to save_submission)
        ps = self._call("moodle_prepare_final_submit", {"cmid": 4002})
        with self.assertRaises(server.MoodleError) as ctx_kind2:
            self._call("moodle_save_submission", {
                "confirm_id": ps["confirm_id"], "cmid": 4002,
                "assign_name": "ConfirmHW", "mode": "append",
                "final_files": ps["final_files"], "removed_files": [],
                "online_text_preview": "不變", "drafts_mode": "draft",
            })
        self.assertIn("種類", str(ctx_kind2.exception))

    def test_parameter_mismatch_rejected(self):
        self.srv.state.add_assignment(assign_id=203, cmid=4003, name="ParamHW", status="new", canedit=True)
        f1 = self._make_file("p.txt", b"p")
        p = self._call("moodle_prepare_submission", {"cmid": 4003, "files": [f1], "mode": "append"})

        # Wrong assign_name
        with self.assertRaises(server.MoodleError):
            self._call("moodle_save_submission", {
                "confirm_id": p["confirm_id"], "cmid": 4003,
                "assign_name": "WrongName", "mode": "append",
                "final_files": ["p.txt"], "removed_files": [],
                "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
            })
        # Wrong final_files
        with self.assertRaises(server.MoodleError):
            self._call("moodle_save_submission", {
                "confirm_id": p["confirm_id"], "cmid": 4003,
                "assign_name": "ParamHW", "mode": "append",
                "final_files": ["other.txt"], "removed_files": [],
                "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
            })
        # Wrong mode
        with self.assertRaises(server.MoodleError):
            self._call("moodle_save_submission", {
                "confirm_id": p["confirm_id"], "cmid": 4003,
                "assign_name": "ParamHW", "mode": "replace",
                "final_files": ["p.txt"], "removed_files": [],
                "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
            })

    def test_snapshot_mismatch_online_and_local_change(self):
        self.srv.state.add_assignment(
            assign_id=204, cmid=4004, name="SnapHW",
            status="draft", canedit=True, cansubmit=True, timemodified=1000,
            existing_files=[{"filename": "old.txt", "content": b"old"}],
        )
        f1 = self._make_file("s1.txt", b"initial")

        # Online mutated after prepare
        p1 = self._call("moodle_prepare_submission", {"cmid": 4004, "files": [f1], "mode": "append"})
        self.srv.state.submissions[204]["timemodified"] = 2000
        with self.assertRaises(server.MoodleError) as ctx1:
            self._call("moodle_save_submission", {
                "confirm_id": p1["confirm_id"], "cmid": 4004,
                "assign_name": "SnapHW", "mode": "append",
                "final_files": p1["final_files"], "removed_files": [],
                "online_text_preview": p1["online_text_preview"], "drafts_mode": p1["drafts_mode"],
            })
        self.assertIn("快照不一致", str(ctx1.exception))

        # Local file mutated after prepare
        p2 = self._call("moodle_prepare_submission", {"cmid": 4004, "files": [f1], "mode": "append"})
        with open(f1, "wb") as fh:
            fh.write(b"modified_content")
        with self.assertRaises(server.MoodleError) as ctx2:
            self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": 4004,
                "assign_name": "SnapHW", "mode": "append",
                "final_files": p2["final_files"], "removed_files": [],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })
        self.assertIn("本機檔案", str(ctx2.exception))

    def test_online_text_preserved_when_omitted_and_nested_plugindata(self):
        self.srv.state.add_assignment(
            assign_id=205, cmid=4005, name="OnlineTextHW",
            status="draft", canedit=True,
            existing_online_text="<p>Keep this text!</p>",
        )
        f1 = self._make_file("doc.txt", b"doc")
        p = self._call("moodle_prepare_submission", {"cmid": 4005, "files": [f1], "mode": "append"})
        self.assertEqual(p["online_text_preview"], "不變")

        saved = self._call("moodle_save_submission", {
            "confirm_id": p["confirm_id"], "cmid": 4005,
            "assign_name": "OnlineTextHW", "mode": "append",
            "final_files": ["doc.txt"], "removed_files": [],
            "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
        })
        self.assertTrue(saved["verified"])
        self.assertEqual(self.srv.state.submissions[205]["online_text"], "<p>Keep this text!</p>")

        # Verify nested plugindata and upload token field in server logs
        save_reqs = [
            r for r in self.srv.state.requests_log
            if r.get("wsfunction") == "mod_assign_save_submission"
        ]
        self.assertEqual(len(save_reqs), 1)
        self.assertEqual(save_reqs[0]["flat"].get("wstoken"), FAKE_TOKEN)
        self.assertEqual(save_reqs[0]["flat"].get("plugindata[onlinetext_editor][text]"), "<p>Keep this text!</p>")

        upload_reqs = [r for r in self.srv.state.requests_log if r["endpoint"] == "/webservice/upload.php"]
        self.assertEqual(len(upload_reqs), 1)
        self.assertEqual(upload_reqs[0]["fields"].get("token"), FAKE_TOKEN)
        self.assertNotIn("wstoken", upload_reqs[0]["fields"])

    def test_warnings_treated_as_failure(self):
        self.srv.state.add_assignment(assign_id=206, cmid=4006, name="WarnHW", status="new", canedit=True)
        f1 = self._make_file("w.txt", b"w")

        # List-style warnings
        self.srv.state.inject_save_warnings = [{"warningcode": "savefailed", "message": "disk full"}]
        p = self._call("moodle_prepare_submission", {"cmid": 4006, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx:
            self._call("moodle_save_submission", {
                "confirm_id": p["confirm_id"], "cmid": 4006,
                "assign_name": "WarnHW", "mode": "append",
                "final_files": ["w.txt"], "removed_files": [],
                "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
            })
        self.assertIn("警告", str(ctx.exception))

        # Dict-style warnings
        self.srv.state.inject_save_warnings = {"warnings": [{"warningcode": "bad", "message": "nope"}]}
        p2 = self._call("moodle_prepare_submission", {"cmid": 4006, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": 4006,
                "assign_name": "WarnHW", "mode": "append",
                "final_files": ["w.txt"], "removed_files": [],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })

    def test_no_retry_on_403_and_429(self):
        self.srv.state.add_assignment(assign_id=207, cmid=4007, name="NoRetryHW", status="new", canedit=True)
        f1 = self._make_file("nr.txt", b"nr")

        for status_code in (403, 429):
            self.srv.state.requests_log.clear()
            self.srv.state.inject_save_http_status = status_code
            p = self._call("moodle_prepare_submission", {"cmid": 4007, "files": [f1], "mode": "append"})
            with self.assertRaises(server.MoodleError):
                self._call("moodle_save_submission", {
                    "confirm_id": p["confirm_id"], "cmid": 4007,
                    "assign_name": "NoRetryHW", "mode": "append",
                    "final_files": ["nr.txt"], "removed_files": [],
                    "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
                })
            save_calls = [
                r for r in self.srv.state.requests_log
                if r.get("wsfunction") == "mod_assign_save_submission"
            ]
            self.assertEqual(len(save_calls), 1, "Must not retry on HTTP %d" % status_code)

    def test_post_save_mismatch_reported_without_retry(self):
        self.srv.state.add_assignment(assign_id=208, cmid=4008, name="MismatchHW", status="new", canedit=True)
        self.srv.state.inject_post_save_mismatch = True
        f1 = self._make_file("m.txt", b"hello")
        p = self._call("moodle_prepare_submission", {"cmid": 4008, "files": [f1], "mode": "append"})
        res = self._call("moodle_save_submission", {
            "confirm_id": p["confirm_id"], "cmid": 4008,
            "assign_name": "MismatchHW", "mode": "append",
            "final_files": ["m.txt"], "removed_files": [],
            "online_text_preview": p["online_text_preview"], "drafts_mode": p["drafts_mode"],
        })
        self.assertFalse(res["verified"])
        self.assertTrue(len(res["mismatches"]) > 0)
        save_calls = [
            r for r in self.srv.state.requests_log
            if r.get("wsfunction") == "mod_assign_save_submission"
        ]
        self.assertEqual(len(save_calls), 1)

    def test_existing_download_html_and_size_mismatch_abort_and_mask_token(self):
        self.srv.state.add_assignment(
            assign_id=209, cmid=4009, name="DlFailHW",
            status="draft", canedit=True,
            existing_files=[{"filename": "old.pdf", "content": b"0123456789"}],
        )
        f_new = self._make_file("new.pdf", b"new")

        # 1) HTML page returned instead of file -> abort, nothing uploaded, no token leak
        self.srv.state.inject_download_mode["old.pdf"] = "html"
        p1 = self._call("moodle_prepare_submission", {"cmid": 4009, "files": [f_new], "mode": "append"})
        self.srv.state.requests_log.clear()
        with self.assertRaises(server.MoodleError) as ctx1:
            self._call("moodle_save_submission", {
                "confirm_id": p1["confirm_id"], "cmid": 4009,
                "assign_name": "DlFailHW", "mode": "append",
                "final_files": ["old.pdf", "new.pdf"], "removed_files": [],
                "online_text_preview": p1["online_text_preview"], "drafts_mode": p1["drafts_mode"],
            })
        self.assertIn("HTML", str(ctx1.exception))
        self.assertNotIn(FAKE_TOKEN, str(ctx1.exception))
        uploads = [r for r in self.srv.state.requests_log if r["endpoint"] == "/webservice/upload.php"]
        self.assertEqual(len(uploads), 0)

        # 2) Truncated size -> abort, nothing uploaded, no token leak
        self.srv.state.inject_download_mode["old.pdf"] = "truncate"
        p2 = self._call("moodle_prepare_submission", {"cmid": 4009, "files": [f_new], "mode": "append"})
        self.srv.state.requests_log.clear()
        with self.assertRaises(server.MoodleError) as ctx2:
            self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": 4009,
                "assign_name": "DlFailHW", "mode": "append",
                "final_files": ["old.pdf", "new.pdf"], "removed_files": [],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })
        self.assertIn("大小不符", str(ctx2.exception))
        self.assertNotIn(FAKE_TOKEN, str(ctx2.exception))
        uploads = [r for r in self.srv.state.requests_log if r["endpoint"] == "/webservice/upload.php"]
        self.assertEqual(len(uploads), 0)

        # 3) sanitize_error directly masks token in URL & plain text
        masked = server.sanitize_error(
            "Failed fetching https://moodle.isu.edu.tw/f?token=%s&x=1 (%s)" % (FAKE_TOKEN, FAKE_TOKEN),
            FAKE_TOKEN,
        )
        self.assertNotIn(FAKE_TOKEN, masked)
        self.assertIn("[REDACTED]", masked)

    def test_whitelist_symlink_directory_duplicate_and_empty_replace(self):
        self.srv.state.add_assignment(
            assign_id=210, cmid=4010, name="ValidateHW",
            status="draft", canedit=True,
            existing_files=[{"filename": unicodedata.normalize("NFC", "café.pdf"), "content": b"old"}],
            max_files=2, max_size_bytes=20, filetypeslist="document", wordlimit=3,
        )

        # Outside whitelist
        outside_file = self._make_file("out.pdf", b"123", directory=self.outside_dir)
        with self.assertRaises(server.MoodleError) as ctx_wl:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [outside_file]})
        self.assertIn("白名單", str(ctx_wl.exception))

        # Symlink file inside whitelist
        target_ok = self._make_file("real.pdf", b"123")
        symlink_path = os.path.join(self.allow_dir, "link.pdf")
        os.symlink(target_ok, symlink_path)
        with self.assertRaises(server.MoodleError) as ctx_sym:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [symlink_path]})
        self.assertIn("符號連結", str(ctx_sym.exception))

        # Directory path
        sub_dir = os.path.join(self.allow_dir, "adir")
        os.makedirs(sub_dir, exist_ok=True)
        with self.assertRaises(server.MoodleError) as ctx_dir:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [sub_dir]})
        self.assertIn("資料夾", str(ctx_dir.exception))

        # Duplicate filename in same batch (two subfolders with same basename)
        f_a = self._make_file("sub1/dup.pdf", b"1")
        f_b = self._make_file("sub2/dup.pdf", b"2")
        with self.assertRaises(server.MoodleError) as ctx_dup:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [f_a, f_b], "mode": "replace"})
        self.assertIn("重複檔名", str(ctx_dup.exception))

        # Append filename collides with existing (NFD vs NFC)
        nfd_name = unicodedata.normalize("NFD", "café.pdf")
        f_nfd = self._make_file(nfd_name, b"123")
        with self.assertRaises(server.MoodleError) as ctx_col:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [f_nfd], "mode": "append"})
        self.assertIn("撞名", str(ctx_col.exception))

        # Replace with empty files and no online_text -> rejected
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [], "mode": "replace"})

        # Disallowed extension
        f_exe = self._make_file("bad.exe", b"123")
        with self.assertRaises(server.MoodleError) as ctx_ext:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [f_exe]})
        self.assertIn("副檔名", str(ctx_ext.exception))

        # Oversize file (>20 bytes)
        f_big = self._make_file("big.pdf", b"x" * 25)
        with self.assertRaises(server.MoodleError) as ctx_sz:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [f_big]})
        self.assertIn("大小", str(ctx_sz.exception))

        # Too many files (1 existing + 2 new = 3 > max_files 2)
        f_1 = self._make_file("one.pdf", b"1")
        f_2 = self._make_file("two.pdf", b"2")
        with self.assertRaises(server.MoodleError) as ctx_cnt:
            self._call("moodle_prepare_submission", {"cmid": 4010, "files": [f_1, f_2], "mode": "append"})
        self.assertIn("超過上限", str(ctx_cnt.exception))

        # Word limit exceeded (>3 words)
        with self.assertRaises(server.MoodleError) as ctx_wl2:
            self._call("moodle_prepare_submission", {
                "cmid": 4010, "files": [], "online_text": "one two three four", "mode": "append",
            })
        self.assertIn("字數", str(ctx_wl2.exception))


class TestV3Supplement(SubmissionTestBase):
    """Tests covering every requirement of SPEC 4.4 v3 (items 1-9) and task B."""

    # 4.4 #1: replace 不能拿來刪檔
    def test_v3_01_replace_cannot_delete_existing_files_only_text(self):
        self.srv.state.add_assignment(
            assign_id=301, cmid=5001, name="V3ReplaceNoDelete",
            status="draft", canedit=True, cansubmit=True,
            existing_files=[{"filename": "keep.pdf", "content": b"keepdata"}],
            existing_online_text="<p>old</p>",
        )
        # Online already has existing files -> mode=replace with files=[] and online_text must be rejected
        with self.assertRaises(server.MoodleError) as ctx:
            self._call("moodle_prepare_submission", {
                "cmid": 5001, "files": [], "online_text": "<p>new text only</p>", "mode": "replace",
            })
        self.assertIn("append", str(ctx.exception))

        # Editing online_text only must use mode=append and keeps existing files
        prep = self._call("moodle_prepare_submission", {
            "cmid": 5001, "files": [], "online_text": "<p>new text only</p>", "mode": "append",
        })
        self.assertEqual(prep["final_files"], ["keep.pdf"])
        self.assertEqual(prep["removed_files"], [])
        self.assertEqual(prep["online_text_preview"], "<p>new text only</p>")
        saved = self._call("moodle_save_submission", {
            "confirm_id": prep["confirm_id"],
            "cmid": prep["cmid"],
            "assign_name": prep["assign_name"],
            "mode": prep["mode"],
            "final_files": prep["final_files"],
            "removed_files": prep["removed_files"],
            "online_text_preview": prep["online_text_preview"],
            "drafts_mode": prep["drafts_mode"],
        })
        self.assertTrue(saved["verified"])
        self.assertEqual([f["filename"] for f in saved["saved_files"]], ["keep.pdf"])
        self.assertEqual(self.srv.state.submissions[301]["online_text"], "<p>new text only</p>")

    # 4.4 #2: save 與 submit 都要帶 online_text_preview 與 drafts_mode 並與預覽比對
    def test_v3_02_save_and_submit_require_preview_and_drafts_mode(self):
        self.srv.state.add_assignment(
            assign_id=302, cmid=5002, name="V3Drafts1",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            existing_online_text="<p>stored text</p>",
        )
        self.srv.state.add_assignment(
            assign_id=303, cmid=5003, name="V3Drafts0",
            submissiondrafts=0, status="new", canedit=True, cansubmit=False,
        )
        f1 = self._make_file("v3_2.txt", b"abc")

        # 1) Unchanged online_text -> preview is "不變", drafts_mode is "draft"
        p_save = self._call("moodle_prepare_submission", {"cmid": 5002, "files": [f1], "mode": "append"})
        self.assertEqual(p_save["online_text_preview"], "不變")
        self.assertEqual(p_save["drafts_mode"], "draft")

        # Wrong online_text_preview rejected
        with self.assertRaises(server.MoodleError) as ctx_ot:
            self._call("moodle_save_submission", {
                "confirm_id": p_save["confirm_id"], "cmid": 5002,
                "assign_name": "V3Drafts1", "mode": "append",
                "final_files": ["v3_2.txt"], "removed_files": [],
                "online_text_preview": "tampered", "drafts_mode": "draft",
            })
        self.assertIn("online_text_preview", str(ctx_ot.exception))

        # Wrong drafts_mode rejected
        with self.assertRaises(server.MoodleError) as ctx_dm:
            self._call("moodle_save_submission", {
                "confirm_id": p_save["confirm_id"], "cmid": 5002,
                "assign_name": "V3Drafts1", "mode": "append",
                "final_files": ["v3_2.txt"], "removed_files": [],
                "online_text_preview": "不變", "drafts_mode": "save_is_final",
            })
        self.assertIn("drafts_mode", str(ctx_dm.exception))

        # 2) Changed long online_text (>200 chars) on drafts=0 -> truncated to 200 & save_is_final
        long_text = "A" * 250
        p_final_save = self._call("moodle_prepare_submission", {
            "cmid": 5003, "files": [f1], "online_text": long_text, "mode": "append",
        })
        self.assertEqual(len(p_final_save["online_text_preview"]), 200)
        self.assertEqual(p_final_save["drafts_mode"], "save_is_final")

        # 3) submit_for_grading also checks online_text_preview and drafts_mode
        p_sub = self._call("moodle_prepare_final_submit", {"cmid": 5002})
        self.assertEqual(p_sub["online_text_preview"], "<p>stored text</p>")
        self.assertEqual(p_sub["drafts_mode"], "draft")
        with self.assertRaises(server.MoodleError) as ctx_sub_ot:
            self._call("moodle_submit_for_grading", {
                "confirm_id": p_sub["confirm_id"], "cmid": 5002,
                "assign_name": "V3Drafts1", "final_files": [],
                "online_text_preview": "wrong", "drafts_mode": "draft",
            })
        self.assertIn("online_text_preview", str(ctx_sub_ot.exception))
        with self.assertRaises(server.MoodleError) as ctx_sub_dm:
            self._call("moodle_submit_for_grading", {
                "confirm_id": p_sub["confirm_id"], "cmid": 5002,
                "assign_name": "V3Drafts1", "final_files": [],
                "online_text_preview": "<p>stored text</p>", "drafts_mode": "save_is_final",
            })
        self.assertIn("drafts_mode", str(ctx_sub_dm.exception))

    # 4.4 #3: 路徑 realpath + commonpath、任意層 symlink 拒絕、save 上傳前再檢一次
    def test_v3_03_path_symlink_component_and_recheck_before_upload(self):
        self.srv.state.add_assignment(
            assign_id=304, cmid=5004, name="V3PathCheck",
            status="draft", canedit=True,
            existing_files=[{"filename": "old.txt", "content": b"old"}],
        )
        # Intermediate directory is a symlink inside whitelist -> rejected
        real_sub = os.path.join(self.allow_dir, "real_sub")
        os.makedirs(real_sub, exist_ok=True)
        real_file = self._make_file("real_sub/ok.txt", b"ok")
        sym_dir = os.path.join(self.allow_dir, "sym_sub")
        os.symlink(real_sub, sym_dir)
        with self.assertRaises(server.MoodleError) as ctx_mid:
            self._call("moodle_prepare_submission", {
                "cmid": 5004, "files": [os.path.join(sym_dir, "ok.txt")], "mode": "append",
            })
        self.assertIn("符號連結", str(ctx_mid.exception))

        # External symlink pointing into whitelist -> rejected
        ext_sym_dir = os.path.join(self.outside_dir, "link_to_allow")
        os.symlink(self.allow_dir, ext_sym_dir)
        with self.assertRaises(server.MoodleError) as ctx_ext:
            self._call("moodle_prepare_submission", {
                "cmid": 5004, "files": [os.path.join(ext_sym_dir, "real_sub", "ok.txt")], "mode": "append",
            })
        self.assertIn("符號連結", str(ctx_ext.exception))

        # Re-check right before upload inside save_submission_tool:
        # swap file to symlink during existing-file download -> must abort before any upload.php call
        prep = self._call("moodle_prepare_submission", {
            "cmid": 5004, "files": [real_file], "mode": "append",
        })
        outside_secret = self._make_file("secret.txt", b"ok", directory=self.outside_dir)
        orig_dl = server.download_existing_file

        def _swap_during_download(*args, **kwargs):
            res = orig_dl(*args, **kwargs)
            os.remove(real_file)
            os.symlink(outside_secret, real_file)
            return res

        self.srv.state.requests_log.clear()
        server.download_existing_file = _swap_during_download
        try:
            with self.assertRaises(server.MoodleError) as ctx_swap:
                self._call("moodle_save_submission", {
                    "confirm_id": prep["confirm_id"],
                    "cmid": prep["cmid"],
                    "assign_name": prep["assign_name"],
                    "mode": prep["mode"],
                    "final_files": prep["final_files"],
                    "removed_files": prep["removed_files"],
                    "online_text_preview": prep["online_text_preview"],
                    "drafts_mode": prep["drafts_mode"],
                })
            self.assertIn("符號連結", str(ctx_swap.exception))
        finally:
            server.download_existing_file = orig_dl

        uploads = [r for r in self.srv.state.requests_log if r["endpoint"] == "/webservice/upload.php"]
        self.assertEqual(len(uploads), 0)

    # 4.4 #4: 快照新欄位、發寫入前先標記已用、重跑 prepare/save 作廢舊 submit 碼、submit 15 分鐘過期
    def test_v3_04_snapshot_fields_and_submit_token_invalidation(self):
        self.srv.state.add_assignment(
            assign_id=305, cmid=5005, name="V3SnapToken",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            submissionstatement="聲明版本 1",
            existing_files=[{"filename": "old.txt", "content": b"old"}],
        )
        f1 = self._make_file("n1.txt", b"n1")

        # 1) Submission statement changed after prepare_final_submit -> snapshot mismatch
        ps1 = self._call("moodle_prepare_final_submit", {"cmid": 5005})
        self.srv.state.assignments[305]["submissionstatement"] = "聲明版本 2"
        with self.assertRaises(server.MoodleError) as ctx_stmt:
            self._call("moodle_submit_for_grading", {
                "confirm_id": ps1["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "final_files": ["old.txt"],
                "online_text_preview": ps1["online_text_preview"], "drafts_mode": ps1["drafts_mode"],
            })
        self.assertIn("快照不一致", str(ctx_stmt.exception))

        # 2) submissiondrafts changed after prepare_submission -> snapshot mismatch
        p_save_snap = self._call("moodle_prepare_submission", {"cmid": 5005, "files": [f1], "mode": "append"})
        self.srv.state.assignments[305]["submissiondrafts"] = 0
        with self.assertRaises(server.MoodleError) as ctx_sd:
            self._call("moodle_save_submission", {
                "confirm_id": p_save_snap["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "mode": "append",
                "final_files": p_save_snap["final_files"], "removed_files": [],
                "online_text_preview": p_save_snap["online_text_preview"],
                "drafts_mode": p_save_snap["drafts_mode"],
            })
        self.assertIn("快照不一致", str(ctx_sd.exception))
        self.srv.state.assignments[305]["submissiondrafts"] = 1

        # 3) prepare_submission invalidates existing submit confirmation
        ps2 = self._call("moodle_prepare_final_submit", {"cmid": 5005})
        p_save2 = self._call("moodle_prepare_submission", {"cmid": 5005, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx_inv1:
            self._call("moodle_submit_for_grading", {
                "confirm_id": ps2["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "final_files": ["old.txt"],
                "online_text_preview": ps2["online_text_preview"], "drafts_mode": ps2["drafts_mode"],
            })
        self.assertIn("作廢", str(ctx_inv1.exception))

        # 4) save_submission marks confirm_id used BEFORE write call (so failed write cannot be replayed)
        #    and invalidates any active submit confirmation
        ps3 = self._call("moodle_prepare_final_submit", {"cmid": 5005})
        self.srv.state.inject_save_http_status = 500
        with self.assertRaises(server.MoodleError):
            self._call("moodle_save_submission", {
                "confirm_id": p_save2["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "mode": "append",
                "final_files": p_save2["final_files"], "removed_files": [],
                "online_text_preview": p_save2["online_text_preview"],
                "drafts_mode": p_save2["drafts_mode"],
            })
        self.srv.state.inject_save_http_status = None
        # Replaying p_save2 must fail as already used
        with self.assertRaises(server.MoodleError) as ctx_used:
            self._call("moodle_save_submission", {
                "confirm_id": p_save2["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "mode": "append",
                "final_files": p_save2["final_files"], "removed_files": [],
                "online_text_preview": p_save2["online_text_preview"],
                "drafts_mode": p_save2["drafts_mode"],
            })
        self.assertIn("已使用", str(ctx_used.exception))
        # ps3 was invalidated by save_submission
        with self.assertRaises(server.MoodleError) as ctx_inv2:
            self._call("moodle_submit_for_grading", {
                "confirm_id": ps3["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "final_files": ["old.txt"],
                "online_text_preview": ps3["online_text_preview"], "drafts_mode": ps3["drafts_mode"],
            })
        self.assertIn("作廢", str(ctx_inv2.exception))

        # 5) submit confirmation expires after 15 minutes
        ps4 = self._call("moodle_prepare_final_submit", {"cmid": 5005})
        self.assertEqual(ps4["expires_in_seconds"], 900)
        server._CONFIRMATIONS[ps4["confirm_id"]]["expires_at"] = time.time() - 1
        with self.assertRaises(server.MoodleError) as ctx_exp:
            self._call("moodle_submit_for_grading", {
                "confirm_id": ps4["confirm_id"], "cmid": 5005,
                "assign_name": "V3SnapToken", "final_files": ["old.txt"],
                "online_text_preview": ps4["online_text_preview"], "drafts_mode": ps4["drafts_mode"],
            })
        self.assertIn("過期", str(ctx_exp.exception))

    # 4.4 #5: load_config 不報錯、在發請求時才報錯、config_report 環境變數優先
    def test_v3_05_load_config_empty_url_deferred_and_config_report_env_priority(self):
        cfg_file = os.path.join(self.outside_dir, "config_env_test.json")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump({"url": "https://disk-only.example.edu", "token": "disk_token_1234567890123456789012"}, fh)
        server.CONFIG_PATH = cfg_file

        # config_report prefers env over config.json
        report = server.config_report()
        self.assertIn(self.srv.url, report)
        self.assertIn("环境变量 MOODLE_URL", report)
        self.assertIn("环境变量 MOODLE_TOKEN", report)

        # Unset MOODLE_URL and point to missing config.json -> load_config returns empty url without raising
        os.environ.pop("MOODLE_URL", None)
        server.CONFIG_PATH = os.path.join(self.outside_dir, "missing_cfg.json")
        cfg = server.load_config()
        self.assertEqual(cfg["url"], "")

        # HTTP helpers raise when URL is empty
        with self.assertRaises(server.MoodleError):
            server.moodle_call("core_webservice_get_site_info", cfg=cfg)
        with self.assertRaises(server.MoodleError):
            server.moodle_write_call("mod_assign_save_submission", {}, cfg=cfg)
        f1 = self._make_file("u.txt", b"u")
        with self.assertRaises(server.MoodleError):
            server.moodle_upload_file(f1, "u.txt", cfg=cfg)
        with self.assertRaises(server.MoodleError):
            server.download_existing_file("https://moodle.isu.edu.tw/f.pdf", os.path.join(self.outside_dir, "x"), 1, cfg=cfg)

    def test_upload_dirs_file_only_accepts_folders_inside_home(self):
        self._allow_patcher.stop()
        try:
            home = os.path.realpath(os.path.expanduser("~"))
            listing = os.path.join(self.outside_dir, "upload_dirs")
            with open(listing, "w", encoding="utf-8") as f:
                f.write("~/school\n\n/\n/etc\n~\n~/.ssh\n~/a/../..\n")
            with mock.patch.object(server, "UPLOAD_DIRS_FILE", listing):
                extra = server._raw_allowed_dirs()[2:]
            self.assertEqual(extra, [os.path.join(home, "school")])
            with mock.patch.object(server, "UPLOAD_DIRS_FILE", listing + ".missing"):
                self.assertEqual(len(server._raw_allowed_dirs()), 2)
        finally:
            self._allow_patcher.start()

    def _bulk_ids(self):
        ids = list(range(9001, 9061))
        for i in ids:
            if i != 9005:  # 9005 刻意不存在
                self.srv.state.add_assignment(assign_id=i, cmid=i, name="Bulk%d" % i,
                                              status="submitted" if i % 2 else "new", timemodified=i)
        return ids

    def _status_calls(self):
        names = [r["wsfunction"] for r in self.srv.state.requests_log if "wsfunction" in r]
        return (names.count("tool_mobile_call_external_functions"),
                names.count("mod_assign_get_submission_status"))

    def test_bulk_states_match_single_and_save_requests(self):
        ids = self._bulk_ids()
        self.srv.state.requests_log.clear()
        bulk = server.submission_states(ids)
        self.assertEqual(self._status_calls(), (3, 1))  # 壞掉的那份才單獨查
        self.assertEqual(bulk, {i: server.submission_state(i) for i in ids})
        self.assertEqual(server.submission_states([]), {})

    def test_bulk_states_fall_back_when_function_missing(self):
        ids = self._bulk_ids()[:8]
        self.srv.state.bulk_enabled = False
        self.assertEqual(server.submission_states(ids), {i: server.submission_state(i) for i in ids})

    # 4.4 #6 & B: submission_state 保持原行為三元組不動、moodle_site_info 印出 uploadfiles/downloadfiles
    def test_v3_06_submission_state_unchanged_and_site_info_flags(self):
        self.srv.state.add_assignment(
            assign_id=306, cmid=5006, name="TeamOriginalState",
            teamsubmission=1, status="submitted", timemodified=12345,
            gradingstatus="graded", canedit=False,
        )
        # Original submission_state returns 3-tuple and only reads lastattempt.submission (not teamsubmission)
        res = server.submission_state(306)
        self.assertIsInstance(res, tuple)
        self.assertEqual(len(res), 3)
        self.assertEqual(res[0], "new")
        self.assertEqual(res[1], 0)
        self.assertTrue(res[2])

        # New detailed_submission_state reads teamsubmission and full flags
        detail = server.detailed_submission_state(306)
        self.assertTrue(detail["has_team_sub"])
        self.assertEqual(detail["status"], "submitted")
        self.assertFalse(detail["canedit"])

        # moodle_site_info prints uploadfiles and downloadfiles
        site_txt = server.call_tool("moodle_site_info", {})
        self.assertIn("uploadfiles：1", site_txt)
        self.assertIn("downloadfiles：1", site_txt)

    # 4.4 #7: 舊檔下載檢查（同網站才附權杖、必須 HTTP 200、攔截 JSON 錯誤、.html 檔允許 text/html）
    def test_v3_07_download_existing_origin_http200_json_error_and_html_file(self):
        self.srv.state.add_assignment(
            assign_id=307, cmid=5007, name="V3DownloadCheck",
            status="draft", canedit=True,
            existing_files=[{"filename": "doc.pdf", "content": b"pdfbytes"}],
        )
        # 1) Cross-origin fileurl -> rejected without attaching token or contacting host
        self.srv.state.custom_fileurls[(307, "doc.pdf")] = "https://evil.example.org/steal/doc.pdf"
        f_new = self._make_file("add.pdf", b"add")
        p_cross = self._call("moodle_prepare_submission", {"cmid": 5007, "files": [f_new], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx_origin:
            self._call("moodle_save_submission", {
                "confirm_id": p_cross["confirm_id"], "cmid": 5007,
                "assign_name": "V3DownloadCheck", "mode": "append",
                "final_files": ["doc.pdf", "add.pdf"], "removed_files": [],
                "online_text_preview": p_cross["online_text_preview"], "drafts_mode": p_cross["drafts_mode"],
            })
        self.assertIn("同一網站", str(ctx_origin.exception))
        self.assertNotIn(FAKE_TOKEN, str(ctx_origin.exception))
        self.srv.state.custom_fileurls.pop((307, "doc.pdf"), None)

        # 2) HTTP 204 and HTTP 302 (non-200) -> rejected
        for mode_code in ("http204", "http302"):
            self.srv.state.inject_download_mode["doc.pdf"] = mode_code
            p_non200 = self._call("moodle_prepare_submission", {"cmid": 5007, "files": [f_new], "mode": "append"})
            with self.assertRaises(server.MoodleError):
                self._call("moodle_save_submission", {
                    "confirm_id": p_non200["confirm_id"], "cmid": 5007,
                    "assign_name": "V3DownloadCheck", "mode": "append",
                    "final_files": ["doc.pdf", "add.pdf"], "removed_files": [],
                    "online_text_preview": p_non200["online_text_preview"],
                    "drafts_mode": p_non200["drafts_mode"],
                })

        # 3) HTTP 200 JSON error object -> intercepted
        self.srv.state.inject_download_mode["doc.pdf"] = "json_error"
        p_json = self._call("moodle_prepare_submission", {"cmid": 5007, "files": [f_new], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx_json:
            self._call("moodle_save_submission", {
                "confirm_id": p_json["confirm_id"], "cmid": 5007,
                "assign_name": "V3DownloadCheck", "mode": "append",
                "final_files": ["doc.pdf", "add.pdf"], "removed_files": [],
                "online_text_preview": p_json["online_text_preview"], "drafts_mode": p_json["drafts_mode"],
            })
        self.assertIn("JSON", str(ctx_json.exception))
        self.srv.state.inject_download_mode.pop("doc.pdf", None)

        # 4) Existing .html file returning text/html -> allowed!
        self.srv.state.add_assignment(
            assign_id=308, cmid=5008, name="V3HtmlExisting",
            status="draft", canedit=True,
            existing_files=[{"filename": "index.html", "content": b"<html><body>HW</body></html>"}],
        )
        p_html = self._call("moodle_prepare_submission", {"cmid": 5008, "files": [f_new], "mode": "append"})
        saved_html = self._call("moodle_save_submission", {
            "confirm_id": p_html["confirm_id"], "cmid": 5008,
            "assign_name": "V3HtmlExisting", "mode": "append",
            "final_files": ["index.html", "add.pdf"], "removed_files": [],
            "online_text_preview": p_html["online_text_preview"], "drafts_mode": p_html["drafts_mode"],
        })
        self.assertTrue(saved_html["verified"])
        self.assertEqual(sorted(f["filename"] for f in saved_html["saved_files"]), ["add.pdf", "index.html"])

    # 4.4 #8: reopened 未存草稿前 final submit 一律拒絕；關閉時間以 canedit/submissionsenabled 與延期為準
    def test_v3_08_reopened_requires_draft_and_cutoff_follows_flags_and_extension(self):
        # reopened (not yet saved as draft) -> final submit must be rejected even if cansubmit=True
        self.srv.state.add_assignment(
            assign_id=309, cmid=5009, name="V3ReopenedStrict",
            submissiondrafts=1, status="reopened", canedit=True, cansubmit=True,
            existing_files=[{"filename": "prev.pdf", "content": b"prev"}],
        )
        with self.assertRaises(server.MoodleError) as ctx_reopen:
            self._call("moodle_prepare_final_submit", {"cmid": 5009})
        self.assertIn("draft", str(ctx_reopen.exception))

        # Past cutoffdate, but server reports canedit=True & submissionsenabled=True (e.g. extension / override) -> allowed
        self.srv.state.add_assignment(
            assign_id=310, cmid=5010, name="V3CutoffFlags",
            duedate=self.now - 7200, cutoffdate=self.now - 3600,
            extensionduedate=self.now + 7200,
            status="new", canedit=True, submissionsenabled=True,
        )
        f1 = self._make_file("ext_ok.pdf", b"ext")
        p_ext = self._call("moodle_prepare_submission", {"cmid": 5010, "files": [f1], "mode": "append"})
        saved_ext = self._call("moodle_save_submission", {
            "confirm_id": p_ext["confirm_id"], "cmid": 5010,
            "assign_name": "V3CutoffFlags", "mode": "append",
            "final_files": ["ext_ok.pdf"], "removed_files": [],
            "online_text_preview": p_ext["online_text_preview"], "drafts_mode": p_ext["drafts_mode"],
        })
        self.assertTrue(saved_ext["verified"])

    # 4.4 #9: 真實 API 參數名與假伺服器嚴格檢查、upload.php JSON error 物件攔截
    def test_v3_09_real_api_param_names_and_fake_server_strict_validation(self):
        self.srv.state.add_assignment(
            assign_id=311, cmid=5011, name="V3ApiParams",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
        )
        # 1) Wrong param names sent directly to fake Moodle must return invalid_parameter_exception
        with self.assertRaises(server.MoodleError) as ctx1:
            server.moodle_write_call("mod_assign_save_submission", {"assignid": 311, "plugindata": {}})
        self.assertIn("invalidparameter", str(ctx1.exception))

        with self.assertRaises(server.MoodleError) as ctx2:
            server.moodle_write_call("mod_assign_save_submission", {
                "assignmentid": 311,
                "plugindata": {"files": 123},
            })
        self.assertIn("invalidparameter", str(ctx2.exception))

        with self.assertRaises(server.MoodleError) as ctx3:
            server.moodle_write_call("mod_assign_save_submission", {
                "assignmentid": 311,
                "plugindata": {"onlinetext_editor": {"text": "hi", "format": 1}},  # missing itemid
            })
        self.assertIn("invalidparameter", str(ctx3.exception))

        with self.assertRaises(server.MoodleError) as ctx4:
            server.moodle_write_call("mod_assign_submit_for_grading", {
                "assignid": 311, "acceptsubmissionstatement": 1,
            })
        self.assertIn("invalidparameter", str(ctx4.exception))

        # 2) upload.php returning JSON error object with error/errorcode -> rejected
        f1 = self._make_file("up.txt", b"up")
        self.srv.state.inject_upload_error_json = {"error": "File too large", "errorcode": "filetoolarge"}
        p_err = self._call("moodle_prepare_submission", {"cmid": 5011, "files": [f1], "mode": "append"})
        with self.assertRaises(server.MoodleError) as ctx_up:
            self._call("moodle_save_submission", {
                "confirm_id": p_err["confirm_id"], "cmid": 5011,
                "assign_name": "V3ApiParams", "mode": "append",
                "final_files": ["up.txt"], "removed_files": [],
                "online_text_preview": p_err["online_text_preview"], "drafts_mode": p_err["drafts_mode"],
            })
        self.assertIn("filetoolarge", str(ctx_up.exception))
        self.srv.state.inject_upload_error_json = None

        # 3) Real save + submit flow sends exact Moodle parameter names and format=1
        self.srv.state.requests_log.clear()
        p_ok = self._call("moodle_prepare_submission", {
            "cmid": 5011, "files": [f1], "online_text": "<p>hello</p>", "mode": "append",
        })
        saved = self._call("moodle_save_submission", {
            "confirm_id": p_ok["confirm_id"], "cmid": 5011,
            "assign_name": "V3ApiParams", "mode": "append",
            "final_files": ["up.txt"], "removed_files": [],
            "online_text_preview": p_ok["online_text_preview"], "drafts_mode": p_ok["drafts_mode"],
        })
        self.assertTrue(saved["verified"])
        save_reqs = [r for r in self.srv.state.requests_log if r.get("wsfunction") == "mod_assign_save_submission"]
        self.assertEqual(len(save_reqs), 1)
        flat = save_reqs[0]["flat"]
        self.assertEqual(flat.get("assignmentid"), "311")
        self.assertNotIn("assignid", flat)
        self.assertIn("plugindata[files_filemanager]", flat)
        self.assertEqual(flat.get("plugindata[onlinetext_editor][text]"), "<p>hello</p>")
        self.assertEqual(flat.get("plugindata[onlinetext_editor][format]"), "1")
        self.assertEqual(flat.get("plugindata[onlinetext_editor][itemid]"), "0")

        p_sub = self._call("moodle_prepare_final_submit", {"cmid": 5011})
        sub_res = self._call("moodle_submit_for_grading", {
            "confirm_id": p_sub["confirm_id"], "cmid": 5011,
            "assign_name": "V3ApiParams", "final_files": ["up.txt"],
            "online_text_preview": p_sub["online_text_preview"], "drafts_mode": p_sub["drafts_mode"],
        })
        self.assertTrue(sub_res["verified"])
        sub_reqs = [r for r in self.srv.state.requests_log if r.get("wsfunction") == "mod_assign_submit_for_grading"]
        self.assertEqual(len(sub_reqs), 1)
        self.assertEqual(sub_reqs[0]["flat"].get("assignmentid"), "311")
        self.assertEqual(sub_reqs[0]["flat"].get("acceptsubmissionstatement"), "1")


class TestCarbonReviewFixes(SubmissionTestBase):
    """Tests covering all 9 fixes from CARBON_REVIEW.md."""

    def _set_assign_config(self, assign_id, plugin, name, value):
        for item in self.srv.state.assignments[assign_id]["configs"]:
            if item["plugin"] == plugin and item["name"] == name:
                item["value"] = str(value)
                return
        raise AssertionError("Config (%s, %s) not found" % (plugin, name))

    # Fix 1: main() calls load_config() without require_url; subprocess initialize + tools/list works
    def test_fix_01_subprocess_server_initialize_and_tools_list(self):
        env = dict(os.environ)
        env["MOODLE_URL"] = "http://127.0.0.1"
        env["MOODLE_TOKEN"] = FAKE_TOKEN
        payload = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc = subprocess.run(
            [sys.executable, os.path.join(REPO_DIR, "server.py")],
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg="stderr: %s" % proc.stderr)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2, msg="stdout: %s" % proc.stdout)
        resp1 = json.loads(lines[0])
        resp2 = json.loads(lines[1])
        self.assertEqual(resp1["id"], 1)
        self.assertEqual(resp1["result"]["serverInfo"]["name"], server.SERVER_NAME)
        self.assertEqual(resp2["id"], 2)
        tool_names = [t["name"] for t in resp2["result"]["tools"]]
        self.assertIn("moodle_save_submission", tool_names)
        self.assertIn("moodle_submit_for_grading", tool_names)

    # Fix 2: empty or whitespace-only online_text rejected in all modes, with or without files
    def test_fix_02_empty_or_whitespace_online_text_rejected_all_modes(self):
        self.srv.state.add_assignment(
            assign_id=401, cmid=6001, name="EmptyTextHW",
            status="draft", canedit=True,
            existing_online_text="<p>existing text</p>",
        )
        f1 = self._make_file("doc.txt", b"doc")
        cases = [
            {"cmid": 6001, "files": [], "online_text": "", "mode": "append"},
            {"cmid": 6001, "files": [f1], "online_text": "", "mode": "append"},
            {"cmid": 6001, "files": [f1], "online_text": "", "mode": "replace"},
            {"cmid": 6001, "files": [], "online_text": "   \t\n ", "mode": "append"},
            {"cmid": 6001, "files": [f1], "online_text": "   ", "mode": "replace"},
        ]
        for args in cases:
            with self.assertRaises(server.MoodleError) as ctx:
                self._call("moodle_prepare_submission", args)
            self.assertIn("要清空線上文字請到 Moodle 網頁操作", str(ctx.exception))

    # Fix 3: online_text=None preserves existing online_format; snapshot & post-save verify check online_format
    def test_fix_03_preserve_online_format_and_snapshot_and_verify(self):
        self.srv.state.add_assignment(
            assign_id=402, cmid=6002, name="FormatHW",
            status="draft", canedit=True,
            existing_online_text="#include <iostream>\nvector<int> v;",
            existing_online_format=2,  # FORMAT_PLAIN
        )
        f1 = self._make_file("code.txt", b"code")

        # 1) online_text omitted -> preserves existing online_format=2
        self.srv.state.requests_log.clear()
        p1 = self._call("moodle_prepare_submission", {"cmid": 6002, "files": [f1], "mode": "append"})
        saved1 = self._call("moodle_save_submission", {
            "confirm_id": p1["confirm_id"], "cmid": 6002,
            "assign_name": "FormatHW", "mode": "append",
            "final_files": p1["final_files"], "removed_files": p1["removed_files"],
            "online_text_preview": p1["online_text_preview"], "drafts_mode": p1["drafts_mode"],
        })
        self.assertTrue(saved1["verified"])
        save_reqs = [r for r in self.srv.state.requests_log if r.get("wsfunction") == "mod_assign_save_submission"]
        self.assertEqual(save_reqs[-1]["flat"].get("plugindata[onlinetext_editor][format]"), "2")
        self.assertEqual(self.srv.state.submissions[402]["online_format"], 2)

        # 2) online_format changes after prepare -> snapshot mismatch rejects save
        f2 = self._make_file("code2.txt", b"code2")
        p2 = self._call("moodle_prepare_submission", {"cmid": 6002, "files": [f2], "mode": "append"})
        self.srv.state.submissions[402]["online_format"] = 4  # FORMAT_MARKDOWN
        with self.assertRaises(server.MoodleError) as ctx_snap:
            self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": 6002,
                "assign_name": "FormatHW", "mode": "append",
                "final_files": p2["final_files"], "removed_files": p2["removed_files"],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })
        self.assertIn("快照不一致", str(ctx_snap.exception))

        # 3) Post-save readback detects online_format mismatch
        p3 = self._call("moodle_prepare_submission", {"cmid": 6002, "files": [f2], "mode": "append"})
        orig_get_status = server._get_full_submission_status
        call_count = {"n": 0}

        def _mutate_format_on_readback(*args, **kwargs):
            call_count["n"] += 1
            res = orig_get_status(*args, **kwargs)
            if call_count["n"] == 2:
                res["online_format"] = 1  # expected 4
            return res

        with mock.patch.object(server, "_get_full_submission_status", side_effect=_mutate_format_on_readback):
            saved3 = self._call("moodle_save_submission", {
                "confirm_id": p3["confirm_id"], "cmid": 6002,
                "assign_name": "FormatHW", "mode": "append",
                "final_files": p3["final_files"], "removed_files": p3["removed_files"],
                "online_text_preview": p3["online_text_preview"], "drafts_mode": p3["drafts_mode"],
            })
        self.assertFalse(saved3["verified"])
        self.assertTrue(any("格式" in m for m in saved3["mismatches"]))

    # Fix 4: MOODLE_MCP_TEST_ALLOW_DIR removed; symlinked whitelist root rejected
    def test_fix_04_no_env_allow_dir_and_symlink_whitelist_root_rejected(self):
        self.srv.state.add_assignment(assign_id=403, cmid=6003, name="WhitelistHW", status="new", canedit=True)
        outside_file = self._make_file("secret.txt", b"secret", directory=self.outside_dir)

        # 1) Setting MOODLE_MCP_TEST_ALLOW_DIR has no effect on real _raw_allowed_dirs
        self._allow_patcher.stop()
        try:
            os.environ["MOODLE_MCP_TEST_ALLOW_DIR"] = self.outside_dir
            self.assertNotIn(self.outside_dir, server._raw_allowed_dirs())
            with self.assertRaises(server.MoodleError) as ctx_env:
                self._call("moodle_prepare_submission", {"cmid": 6003, "files": [outside_file]})
            self.assertIn("白名單", str(ctx_env.exception))
        finally:
            os.environ.pop("MOODLE_MCP_TEST_ALLOW_DIR", None)
            self._allow_patcher.start()

        # 2) Whitelist root that is itself a symlink pointing outside must be rejected
        sym_root = os.path.join(self.allow_dir, "sym_root")
        os.symlink(self.outside_dir, sym_root)
        with mock.patch.object(server, "_raw_allowed_dirs", return_value=[sym_root]):
            with self.assertRaises(server.MoodleError):
                self._call("moodle_prepare_submission", {
                    "cmid": 6003, "files": [os.path.join(sym_root, "secret.txt")],
                })
            with self.assertRaises(server.MoodleError):
                self._call("moodle_prepare_submission", {
                    "cmid": 6003, "files": [outside_file],
                })

    # Fix 5: readback failure after write returns non-error with written=True, verified=False
    def test_fix_05_readback_failure_after_save_and_submit(self):
        self.srv.state.add_assignment(
            assign_id=404, cmid=6004, name="ReadbackFailHW",
            submissiondrafts=1, status="new", canedit=True, cansubmit=False,
        )
        f1 = self._make_file("rb.txt", b"rb")
        orig_get_status = server._get_full_submission_status

        # 1) save_submission: first live check succeeds, post-save readback raises MoodleError
        p_save = self._call("moodle_prepare_submission", {"cmid": 6004, "files": [f1], "mode": "append"})
        save_calls = {"n": 0}

        def _fail_second_read(*args, **kwargs):
            save_calls["n"] += 1
            if save_calls["n"] == 2:
                raise server.MoodleError("HTTP 502: Bad Gateway token=%s" % FAKE_TOKEN)
            return orig_get_status(*args, **kwargs)

        with mock.patch.object(server, "_get_full_submission_status", side_effect=_fail_second_read):
            res_save = self._call("moodle_save_submission", {
                "confirm_id": p_save["confirm_id"], "cmid": 6004,
                "assign_name": "ReadbackFailHW", "mode": "append",
                "final_files": p_save["final_files"], "removed_files": p_save["removed_files"],
                "online_text_preview": p_save["online_text_preview"], "drafts_mode": p_save["drafts_mode"],
            })
        self.assertTrue(res_save["written"])
        self.assertFalse(res_save["verified"])
        self.assertIn("已寫入 Moodle，但讀回驗證失敗，請到網頁核對", res_save["message"])
        self.assertNotIn(FAKE_TOKEN, res_save["message"])

        # 2) submit_for_grading: first live check succeeds, post-submit readback raises MoodleError
        p_sub = self._call("moodle_prepare_final_submit", {"cmid": 6004})
        sub_calls = {"n": 0}

        def _fail_second_read_sub(*args, **kwargs):
            sub_calls["n"] += 1
            if sub_calls["n"] == 2:
                raise server.MoodleError("HTTP 504: Gateway Timeout")
            return orig_get_status(*args, **kwargs)

        with mock.patch.object(server, "_get_full_submission_status", side_effect=_fail_second_read_sub):
            res_sub = self._call("moodle_submit_for_grading", {
                "confirm_id": p_sub["confirm_id"], "cmid": 6004,
                "assign_name": "ReadbackFailHW", "final_files": p_sub["final_files"],
                "online_text_preview": p_sub["online_text_preview"], "drafts_mode": p_sub["drafts_mode"],
            })
        self.assertTrue(res_sub["written"])
        self.assertFalse(res_sub["verified"])
        self.assertIn("已寫入 Moodle，但讀回驗證失敗，請到網頁核對", res_sub["message"])

    # Fix 6: (filepath, filename) keyed verification, preview shows filepath, drafts=0 checks status==submitted
    def test_fix_06_filepath_keyed_verify_preview_and_drafts0_status(self):
        self.srv.state.add_assignment(
            assign_id=405, cmid=6005, name="SubdirSameNameHW",
            submissiondrafts=1, status="draft", canedit=True, cansubmit=True,
            existing_files=[
                {"filename": "main.cpp", "filepath": "/dir1/", "content": b"0123456789"},
                {"filename": "main.cpp", "filepath": "/dir2/", "content": b"0123456789012345678901234"},
            ],
        )
        f_extra = self._make_file("readme.txt", b"hi")

        # Preview final_files includes filepath for non-root files
        p1 = self._call("moodle_prepare_submission", {"cmid": 6005, "files": [f_extra], "mode": "append"})
        self.assertEqual(p1["final_files"], ["/dir1/main.cpp", "/dir2/main.cpp", "readme.txt"])

        # Prepare final submit also shows filepath
        p_final = self._call("moodle_prepare_final_submit", {"cmid": 6005})
        self.assertEqual(p_final["final_files"], ["/dir1/main.cpp", "/dir2/main.cpp"])

        # Dropping one of the files after save must be detected with (filepath, filename) key
        p2 = self._call("moodle_prepare_submission", {"cmid": 6005, "files": [], "online_text": "updated", "mode": "append"})
        self.srv.state.inject_post_save_drop_last = True
        try:
            saved_drop = self._call("moodle_save_submission", {
                "confirm_id": p2["confirm_id"], "cmid": 6005,
                "assign_name": "SubdirSameNameHW", "mode": "append",
                "final_files": p2["final_files"], "removed_files": p2["removed_files"],
                "online_text_preview": p2["online_text_preview"], "drafts_mode": p2["drafts_mode"],
            })
        finally:
            self.srv.state.inject_post_save_drop_last = False
        self.assertFalse(saved_drop["verified"])
        self.assertTrue(any("/dir2/main.cpp" in m for m in saved_drop["mismatches"]))

        # submissiondrafts=0 but server stays draft -> verified must be False
        self.srv.state.add_assignment(
            assign_id=406, cmid=6006, name="Drafts0StatusHW",
            submissiondrafts=0, status="new", canedit=True, cansubmit=False,
        )
        p_d0 = self._call("moodle_prepare_submission", {"cmid": 6006, "files": [f_extra], "mode": "append"})
        self.srv.state.inject_save_stay_draft = True
        try:
            saved_d0 = self._call("moodle_save_submission", {
                "confirm_id": p_d0["confirm_id"], "cmid": 6006,
                "assign_name": "Drafts0StatusHW", "mode": "append",
                "final_files": p_d0["final_files"], "removed_files": p_d0["removed_files"],
                "online_text_preview": p_d0["online_text_preview"], "drafts_mode": p_d0["drafts_mode"],
            })
        finally:
            self.srv.state.inject_save_stay_draft = False
        self.assertFalse(saved_d0["verified"])
        self.assertTrue(any("submitted" in m for m in saved_d0["mismatches"]))

    # Fix 7: multi-part .tar.gz and MIME type matching in accepted_extensions
    def test_fix_07_filetypes_tar_gz_and_mime_type(self):
        self.srv.state.add_assignment(
            assign_id=407, cmid=6007, name="FiletypesHW",
            status="new", canedit=True,
            filetypeslist=".tar.gz, application/pdf",
        )
        f_targz = self._make_file("bundle.tar.gz", b"gz")
        f_pdf = self._make_file("report.pdf", b"%PDF")
        f_gz = self._make_file("only.gz", b"gz")
        f_py = self._make_file("bad.py", b"print(1)")

        p_ok = self._call("moodle_prepare_submission", {
            "cmid": 6007, "files": [f_targz, f_pdf], "mode": "append",
        })
        self.assertEqual(p_ok["final_files"], ["bundle.tar.gz", "report.pdf"])

        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 6007, "files": [f_gz], "mode": "append"})
        with self.assertRaises(server.MoodleError):
            self._call("moodle_prepare_submission", {"cmid": 6007, "files": [f_py], "mode": "append"})

    # Fix 8: max_size, wordlimit, max_files only enforced when > 0 (-1 and 0 mean unlimited)
    def test_fix_08_negative_and_zero_limits_mean_unlimited(self):
        self.srv.state.usermaxuploadfilesize = -1
        self.srv.state.add_assignment(
            assign_id=408, cmid=6008, name="UnlimitedHW",
            status="new", canedit=True,
            max_files=-1,
            max_size_bytes=0,  # falls back to site_info.usermaxuploadfilesize == -1
            wordlimit=-1,
        )
        f1 = self._make_file("bigish.txt", b"x" * 1024)
        p = self._call("moodle_prepare_submission", {
            "cmid": 6008,
            "files": [f1],
            "online_text": "one two three four five six",
            "mode": "append",
        })
        self.assertEqual(p["final_files"], ["bigish.txt"])

    # Fix 9: snapshot includes plugin configs & per-file timemodified; mismatch invalidates confirm_id
    def test_fix_09_snapshot_configs_and_file_timemodified_invalidate_confirm(self):
        self.srv.state.add_assignment(
            assign_id=409, cmid=6009, name="SnapConfigHW",
            status="draft", canedit=True,
            file_enabled=True, onlinetext_enabled=True,
            max_files=5, max_size_bytes=1024, filetypeslist=".txt", wordlimit=100,
            timemodified=1000,
            existing_files=[{"filename": "old.txt", "content": b"old", "timemodified": 1000}],
        )
        f1 = self._make_file("new.txt", b"new")

        def _try_save(prep):
            return self._call("moodle_save_submission", {
                "confirm_id": prep["confirm_id"], "cmid": 6009,
                "assign_name": "SnapConfigHW", "mode": "append",
                "final_files": prep["final_files"], "removed_files": prep["removed_files"],
                "online_text_preview": prep["online_text_preview"], "drafts_mode": prep["drafts_mode"],
            })

        # 1) Teacher disables file plugin after prepare -> rejected AND confirm_id invalidated
        p1 = self._call("moodle_prepare_submission", {"cmid": 6009, "files": [f1], "mode": "append"})
        self._set_assign_config(409, "file", "enabled", "0")
        with self.assertRaises(server.MoodleError) as ctx1:
            _try_save(p1)
        self.assertIn("快照不一致", str(ctx1.exception))
        # Even if reverted, p1 is already invalidated
        self._set_assign_config(409, "file", "enabled", "1")
        with self.assertRaises(server.MoodleError) as ctx1_inv:
            _try_save(p1)
        self.assertIn("作廢", str(ctx1_inv.exception))

        # 2) Teacher changes max_files / max_size / filetypeslist / wordlimit / onlinetext_enabled
        mutations = [
            ("onlinetext", "enabled", "0", "1"),
            ("file", "maxfilesubmissions", "1", "5"),
            ("file", "maxsubmissionsizebytes", "10", "1024"),
            ("file", "filetypeslist", ".pdf", ".txt"),
            ("onlinetext", "wordlimit", "10", "100"),
        ]
        for plugin, cname, mutated, orig in mutations:
            p = self._call("moodle_prepare_submission", {"cmid": 6009, "files": [f1], "mode": "append"})
            self._set_assign_config(409, plugin, cname, mutated)
            try:
                with self.assertRaises(server.MoodleError) as ctx_m:
                    _try_save(p)
                self.assertIn("快照不一致", str(ctx_m.exception))
            finally:
                self._set_assign_config(409, plugin, cname, orig)

        # 3) Existing file timemodified changes (even if submission.timemodified stays 1000)
        p_ft = self._call("moodle_prepare_submission", {"cmid": 6009, "files": [f1], "mode": "append"})
        self.srv.state.submissions[409]["files"][0]["timemodified"] = 1005
        with self.assertRaises(server.MoodleError) as ctx_ft:
            _try_save(p_ft)
        self.assertIn("快照不一致", str(ctx_ft.exception))


if __name__ == "__main__":
    unittest.main()
