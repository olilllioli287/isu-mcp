"""離線測試：用自編的假頁面，不連學校網站。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


class TestAcademicQuery(unittest.TestCase):
    SEARCH = ("<p>共 21 筆資料</p><table><tr>" + "".join("<td>%s</td>" % h for h in (
        ["序號", "課程代號", "課程名稱"] + ["x"] * 16)) + "</tr><tr><td>1</td><td><a href=\"wap_130022.asp?q_setyear=115&qcr_code=A0000001\"> A0000001 </a></td>"
        "<td>測試課</td><td>測一</td><td><a href=\"wap_130140_dip.asp?q_setyear=115&setterm=1&q_emp_no=12345\"> 某師 </a><a>......</a></td>"
        "<td>3</td><td>必</td><td></td><td>60</td><td>59</td><td>03701</td><td></td><td>234</td><td></td><td></td><td></td><td></td><td></td><td>註</td></tr></table>")

    def test_course_search(self):
        d = server.parse_course_search(self.SEARCH)
        c = d["data"]["courses"][0]
        self.assertEqual((c["course_code"], c["teacher"], c["teacher_no"], c["times"]),
                         ("A0000001", "某師", "12345", {"二": "234"}))
        self.assertEqual((d["data"]["total"], d["data"]["truncated"]), (21, True))
        self.assertTrue(server.parse_course_search("<p>查無符合條件資料</p>")["empty"])
        self.assertEqual(server.parse_course_search("<p>改版了</p>")["error"], "layout_changed")

    def test_syllabus(self):
        page = "<div>授課計畫表</div><div>授課計畫表</div><p>1</p><p>A0000001</p><p>測試課</p><p>課程描述</p><p>[Course(Syllabus) Inquiry]</p><p>EN</p>"
        d = server.parse_syllabus(page, "A0000001")
        self.assertIn("測試課", d["data"]["text"])
        self.assertNotIn("EN", d["data"]["text"])
        self.assertTrue(server.parse_syllabus(page.replace("<p>測試課</p>", ""), "A0000001")["empty"])

    def test_office_hours(self):
        page = ("<p>老師: 某師</p><p>研究室：</p><p>R1</p><table><tr>" + "".join("<td>%s</td>" % h for h in ["節次"] + list("一二三四五六日"))
                + "</tr><tr><td>1 08:20 | 09:10</td><td>Office Hour</td><td>【X】課</td>" + "<td></td>" * 5 + "</tr></table>")
        d = server.parse_office_hours(page)["data"]
        self.assertEqual((d["teacher"], len(d["office_hours"]), len(d["classes"])), ("某師", 1, 1))
        self.assertEqual(d["office_hours"][0]["time"], "08:20-09:10")

    def test_bad_args_rejected_before_network(self):
        for name, args in (("netreg_syllabus", {"course_code": "../x"}), ("netreg_office_hours", {"teacher_no": "1&x=2"}),
                           ("netreg_course_search", {}), ("netreg_syllabus", {"course_code": "A0000001", "term": "9"})):
            with self.assertRaises(server.NetregError):
                server._academic_query(None, name, args)


class TestPageGuard(unittest.TestCase):
    def test_blocked_and_unknown_pages(self):
        for path in ("wap_13/wap_130810.asp", "wap_00/wap_001400.asp", "wap_22/wap_220010.asp",
                     "../main.asp", "https://example.com/", "wap_99/wap_990000.asp", "wap_13/wap_130430.asp?x=1"):
            with self.assertRaises(server.NetregError):
                server.validate_page_path(path)
        self.assertEqual(server.validate_page_path("wap_13/wap_130430.asp"), "wap_13/wap_130430.asp")


if __name__ == "__main__":
    unittest.main()
