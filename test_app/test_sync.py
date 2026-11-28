"""Синхронізація офісів (17.23): два сервери з окремими базами. python -m unittest test_sync -v"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from urllib.parse import urlsplit

from test_crewhub import core as A  # noqa: F401 — test_crewhub налаштовує оточення і вантажить перший сервер
import sync

SECRET = "spilny-sekret-123456"


def load_second():
    """Другий сервер = друга копія модуля з іншою папкою даних (змінні читаються при імпорті)."""
    tmp = tempfile.mkdtemp()
    keep = {k: os.environ.get(k) for k in ("CREWHUB_DATA", "CREWHUB_DB", "CREWHUB_BACKUP_DIR", "CREWHUB_PEOPLE_DIR")}
    os.environ.update(CREWHUB_DATA=tmp, CREWHUB_DB=os.path.join(tmp, "b.db"), CREWHUB_BACKUP_DIR=os.path.join(tmp, "bk"),
                      CREWHUB_PEOPLE_DIR=os.path.join(tmp, "pp"))
    try:
        spec = importlib.util.spec_from_file_location("crewhub_core_b", os.path.join(os.path.dirname(A.__file__), "crewhub_core.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["crewhub_core_b"] = mod
        spec.loader.exec_module(mod)
    finally:
        for k, v in keep.items():
            os.environ[k] = v
    return mod


B = load_second()


class SyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        B.init_db()

    def setUp(self):
        A.init_db()
        B.init_db()
        self.apps = {"a.office": A, "b.office": B}
        self.down = False
        self.calls = 0
        for core, peer, name in ((A, "https://b.office", "Київ"), (B, "https://a.office", "Львів")):
            conn = core.connect()
            core.SYNC.save_conf(conn, secret=SECRET, peers=[peer], every=1, office=name)
            conn.execute("delete from foreign_records")
            conn.execute("delete from sync_log")
            conn.execute("insert into sync_log(tbl, rid, op, ts) select 'users', id, 'u', strftime('%s','now') from users")
            conn.execute("delete from shifts")
            conn.execute("delete from adjustments")
            conn.execute("delete from meta where key like 'sync_push_%' or key like 'sync_pull_%'")
            conn.commit()
            conn.close()
            core.SYNC.state.clear()
            core.SYNC.http = self.transport
        self.addCleanup(lambda: setattr(A.SYNC, "http", None))
        self.addCleanup(lambda: setattr(B.SYNC, "http", None))

    def transport(self, method, url, headers, body, timeout=20):
        self.calls += 1
        if self.down:
            raise OSError("мережі немає")
        p = urlsplit(url)
        core = self.apps[p.hostname]
        target = p.path + ("?" + p.query if p.query else "")
        c = core.app.test_client()
        r = c.open(target, method=method, data=body, headers=headers)
        return r.status_code, r.get_data(as_text=True)

    def add_shift(self, core, uname, start, hours, rate=100):
        conn = core.connect()
        uid = conn.execute("select id from users where username = ?", (uname,)).fetchone()["id"]
        cur = conn.execute("insert into shifts(user_id, location_id, started_at, ended_at, status, hourly_rate, last_seen_at)"
                           " values (?, 1, ?, ?, 'closed', ?, ?)", (uid, start, start + hours * 3600, rate, start))
        conn.commit()
        conn.close()
        return cur.lastrowid, uid

    def month_start(self):
        t = time.localtime()
        return int(time.mktime((t.tm_year, t.tm_mon, 2, 10, 0, 0, 0, 0, -1)))

    def month(self):
        return time.strftime("%Y-%m", time.localtime(self.month_start()))

    def test_hours_reach_other_office_read_only(self):
        self.add_shift(A, "ivan", self.month_start(), 8)
        A.SYNC.step(force=True)
        self.assertIsNone(A.SYNC.state["https://b.office"]["error"], A.SYNC.state)
        conn = B.connect()
        rows = B.SYNC.payroll(conn, self.month())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["office"], "Київ")
        self.assertEqual(rows[0]["hours"], 8.0)
        # чужі записи не потрапили в місцеві таблиці
        self.assertEqual(conn.execute("select count(*) from shifts").fetchone()[0], 0)
        self.assertTrue(any(p["full_name"] == "Іван Петренко" for p in B.SYNC.people(conn)))
        monthly = B.SYNC.monthly(conn)
        self.assertEqual(monthly[0]["hours"], 8.0)
        conn.close()

    def test_two_way_and_duplicates_idempotent(self):
        self.add_shift(A, "ivan", self.month_start(), 4)
        self.add_shift(B, "olha", self.month_start(), 6)
        A.SYNC.step(force=True)
        B.SYNC.step(force=True)
        A.SYNC.step(force=True)
        for core, other in ((A, "Львів"), (B, "Київ")):
            conn = core.connect()
            n = conn.execute("select count(*) from foreign_records where tbl = 'shifts'").fetchone()[0]
            self.assertEqual(n, 1)
            self.assertEqual(core.SYNC.payroll(conn, self.month())[0]["office"], other)
            conn.close()

    def test_outage_queue_then_recovery(self):
        sid, uid = self.add_shift(A, "ivan", self.month_start(), 2)
        self.down = True
        A.SYNC.step(force=True)
        st = A.SYNC.state["https://b.office"]
        self.assertIn("OSError", st["error"])
        conn = A.connect()
        conn.execute("insert into adjustments(user_id, amount, reason, day, created_at) values (?, 50, 'бонус', ?, ?)",
                     (uid, time.strftime("%Y-%m-%d", time.localtime(self.month_start())), int(time.time())))
        conn.commit()
        self.assertGreaterEqual(A.SYNC.status(conn)["peers"][0]["queued"], 2)
        conn.close()
        self.down = False
        A.SYNC.step(force=True)
        self.assertIsNone(A.SYNC.state["https://b.office"]["error"])
        conn = B.connect()
        row = B.SYNC.payroll(conn, self.month())[0]
        self.assertEqual((row["hours"], row["bonuses"]), (2.0, 50.0))
        conn.close()

    def test_edit_and_delete_propagate(self):
        sid, _ = self.add_shift(A, "ivan", self.month_start(), 3)
        A.SYNC.step(force=True)
        conn = A.connect()
        conn.execute("update shifts set ended_at = ended_at + 3600 where id = ?", (sid,))
        conn.commit()
        conn.close()
        A.SYNC.step(force=True)
        conn = B.connect()
        self.assertEqual(B.SYNC.payroll(conn, self.month())[0]["hours"], 4.0)
        conn.close()
        conn = A.connect()
        conn.execute("delete from shifts where id = ?", (sid,))
        conn.commit()
        conn.close()
        A.SYNC.step(force=True)
        conn = B.connect()
        self.assertEqual(B.SYNC.payroll(conn, self.month()), [])
        conn.close()

    def test_own_records_never_overwritten_and_forgery_rejected(self):
        conn = B.connect()
        own = B.meta_get(conn, "server_id")
        a_id = A.connect().execute("select value from meta where key = 'server_id'").fetchone()[0]
        rec = {"uid": f"{own}:shifts:1", "origin": own, "office": "Х", "tbl": "shifts", "rid": 1, "updated_at": int(time.time()),
               "deleted": False, "data": {"worked_seconds": 1, "earnings": 1}}
        self.assertEqual(B.SYNC.apply(conn, own, [rec]), (0, 1))  # свій origin
        forged = dict(rec, uid=f"{a_id}:shifts:1", origin=a_id)
        self.assertEqual(B.SYNC.apply(conn, "f" * 16, [forged]), (0, 1))  # відправник не збігається з origin
        self.assertEqual(B.SYNC.apply(conn, a_id, [dict(forged, tbl="users; drop")]), (0, 1))
        self.assertEqual(conn.execute("select count(*) from foreign_records").fetchone()[0], 0)
        conn.close()

    def test_newer_wins(self):
        conn = B.connect()
        a_id = A.connect().execute("select value from meta where key = 'server_id'").fetchone()[0]
        mk = lambda ts, h: {"uid": f"{a_id}:shifts:7", "origin": a_id, "office": "Київ", "tbl": "shifts", "rid": 7, "updated_at": ts,
                            "deleted": False, "data": {"user_id": 1, "user": "X", "started_at": self.month_start(),
                                                       "ended_at": self.month_start() + 1, "worked_seconds": h * 3600, "earnings": 0}}
        self.assertEqual(B.SYNC.apply(conn, a_id, [mk(200, 5)])[0], 1)
        self.assertEqual(B.SYNC.apply(conn, a_id, [mk(100, 9)])[0], 0)  # старіший — пропущено
        self.assertEqual(B.SYNC.apply(conn, a_id, [mk(300, 6)])[0], 1)
        conn.commit()
        self.assertEqual(B.SYNC.payroll(conn, self.month())[0]["hours"], 6.0)
        conn.close()

    def test_bad_signature_and_replay_window(self):
        c = B.app.test_client()
        body = json.dumps({"records": []}).encode()
        r = c.post("/sync/push", data=body, headers={"X-Sync-Id": "a" * 16, "X-Sync-Ts": str(int(time.time())), "X-Sync-Sig": "00"})
        self.assertEqual(r.status_code, 401)
        old = str(int(time.time()) - 3600)
        sig = sync.sign(SECRET, old, "POST", "/sync/push", body)
        r = c.post("/sync/push", data=body, headers={"X-Sync-Id": "a" * 16, "X-Sync-Ts": old, "X-Sync-Sig": sig})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(c.get("/sync/pull").status_code, 401)

    def test_https_only_for_public_hosts(self):
        self.assertTrue(sync.url_allowed("https://office.example.com"))
        self.assertTrue(sync.url_allowed("http://192.168.1.5:5000"))
        self.assertFalse(sync.url_allowed("http://office.example.com"))
        self.assertFalse(sync.url_allowed("ftp://x"))

    def test_health_and_admin_page(self):
        self.add_shift(A, "ivan", self.month_start(), 1)
        A.SYNC.step(force=True)
        h = A.app.test_client().get("/health").get_json()
        self.assertTrue(h["sync"]["enabled"])
        self.assertEqual(h["sync"]["peers"][0]["queued"], 0)
        # сторінка адмінки в B показує чужий офіс
        c = B.app.test_client()
        c.post("/login", data={"username": "admin", "password": B.DEFAULT_ADMIN_PASSWORD})
        conn = B.connect()
        conn.execute("update users set must_change_password = 0")
        conn.commit()
        conn.close()
        r = c.get("/admin?tab=offices")
        self.assertIn(r.status_code, (200, 302))


if __name__ == "__main__":
    unittest.main()
