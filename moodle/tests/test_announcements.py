import importlib.util, os, sys, json
spec = importlib.util.spec_from_file_location("server", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

# --- 離線：stub moodle_call ---
calls = []
def fake(fn, params=None, cfg=None):
    calls.append((fn, params))
    if fn == "core_webservice_get_site_info": return {"userid": 1, "sitename": "T", "username": "u"}
    if fn == "core_enrol_get_users_courses": return [{"id": 7, "shortname": "N", "fullname": "計網概"}, {"id": 8, "shortname": "X", "fullname": "無公告課"}]
    if fn == "mod_forum_get_forums_by_courses":
        return [{"id": 70, "type": "news"}, {"id": 71, "type": "general"}] if params["courseids"] == [7] else [{"id": 80, "type": "general"}]
    if fn == "mod_forum_get_forum_discussions":
        assert params["forumid"] == 70
        return {"discussions": [
            {"discussion": 1, "name": "舊公告 &amp; 補充", "message": "<p>舊</p>", "timemodified": 1000, "userfullname": "老師", "pinned": False},
            {"discussion": 2, "name": "期末考範圍", "message": "<p>第1&amp;2章<br>第5章</p><div>請帶&nbsp;計算機</div>", "timemodified": 2000, "userfullname": "老師", "pinned": True},
        ]}
    if fn == "core_course_get_updates_since": return {"instances": []}
    raise AssertionError(fn)
m.moodle_call = fake
cfg = {"url": "https://example.test", "token": "x"}
rows = m.announcements(cfg=cfg, limit=5)
assert [r["title"] for r in rows] == ["期末考範圍", "舊公告 & 補充"], rows
assert rows[0]["message"] == "第1&2章\n第5章\n請帶 計算機", repr(rows[0]["message"])
assert rows[0]["url"] == "https://example.test/mod/forum/discuss.php?d=2" and rows[0]["pinned"]
assert [r["title"] for r in m.announcements(cfg=cfg, limit=5, since=1500)] == ["期末考範圍"]
assert len(m.announcements(cfg=cfg, limit=1)) == 1
ru = m.recent_updates(cfg=cfg, days=36500)
assert any(r["component"] == "announcement" and r["name"] == "期末考範圍" for r in ru), ru
assert not any(r.get("component") == "announcement" for r in m.recent_updates(cfg=cfg, days=36500, include_announcements=False))
txt = m.call_tool("moodle_announcements", {"course_id": 7, "limit": 2, "max_chars": 100}) if False else None
print("離線測試 OK：公告排序/去HTML/since/limit/recent_updates 整合")
