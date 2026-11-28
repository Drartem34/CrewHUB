"""Тести 17.22: дей-офф лише в будні, «Очистити» в «Безпека сьогодні», зведення по місяцях.
python -m unittest test_summary_security -v"""
import unittest
from datetime import date, timedelta

from test_crewhub import CrewHubBase, core


def next_weekday(wd, after=None):
    d = (after or date.today()) + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d


class DayoffWeekdaysTest(CrewHubBase):
    def test_weekend_rejected_weekday_ok(self):
        with core.connect() as c:
            uid = c.execute("select id from users where username = 'ivan'").fetchone()[0]
            sat, mon = next_weekday(5), next_weekday(0)
            err = core.dayoff_limit_error(c, uid, sat)
            self.assertIn("вихідний", err)
            self.assertIn("вихідний", core.dayoff_limit_error(c, uid, mon, mon + timedelta(days=6)))  # діапазон із сб/нд
            self.assertIsNone(core.dayoff_limit_error(c, uid, mon))

    def test_auto_dayoffs_only_weekdays(self):
        with core.connect() as c:
            admin = c.execute("select * from users where role = 'admin'").fetchone()
            nxt = (date.today().replace(day=28) + timedelta(days=8)).replace(day=1)
            core.auto_dayoffs(c, nxt, admin)
            days = [date.fromisoformat(r[0]) for r in c.execute("select starts_on from requests where type = 'day_off'")]
            self.assertTrue(all(d.weekday() < 5 for d in days), days)


class SecurityClearTest(CrewHubBase):
    def test_clear_hides_denied_but_keeps_log(self):
        admin = self.login("admin", "admin123")
        with core.connect() as c:
            c.execute("insert into conn_log(event, allowed, created_at) values ('start_denied', 0, ?)", (core.now(),))
            before = c.execute("select count(*) from conn_log").fetchone()[0]
            self.assertGreaterEqual(core.dashboard_stats(c)["denied_today"], 1)
        r = admin.post("/admin/security/clear")
        self.assertEqual(r.status_code, 302)
        with core.connect() as c:
            self.assertEqual(core.dashboard_stats(c)["denied_today"], 0)
            self.assertEqual(core.dashboard_stats(c)["suspicious"], [])
            self.assertEqual(c.execute("select count(*) from conn_log").fetchone()[0], before)  # журнал цілий
        self.assertEqual(admin.get("/api/live").status_code, 200)

    def test_clear_admin_only(self):
        ivan = self.login("ivan")
        self.assertIn(ivan.post("/admin/security/clear").status_code, (302, 403))
        with core.connect() as c:
            self.assertIsNone(core.meta_get(c, "security_cleared_at"))


class SummaryTest(CrewHubBase):
    def seed(self):
        with core.connect() as c:
            uid = c.execute("select id from users where username = 'ivan'").fetchone()[0]
            c.execute("insert into adjustments(user_id, amount, reason, day, created_at) values (?, 100, 'б', '2020-03-05', 0)", (uid,))
            c.execute("insert into adjustments(user_id, amount, reason, day, created_at) values (?, -30, 'ш', '2020-03-06', 0)", (uid,))

    def test_rows_and_filters(self):
        self.seed()
        with core.connect() as c:
            self.assertIn("2020-03", core.summary_months(c))
            rows = [r for r in core.summary_rows(c, "2020-03") if r["loc_id"] == "all"]
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["bonuses"], rows[0]["penalties"]), (100, -30))
            self.assertEqual(rows[0]["total"], 70)
            self.assertEqual(core.summary_rows(c, "2020-03", 999), [])

    def test_page_and_csv(self):
        self.seed()
        admin = self.login("admin", "admin123")
        self.assertEqual(admin.get("/admin?tab=summary").status_code, 200)
        r = admin.get("/admin/summary.csv?month=2020-03")
        self.assertEqual(r.status_code, 200)
        self.assertIn("2020-03", r.get_data(as_text=True))
        self.assertIn("Разом", r.get_data(as_text=True))
        self.assertEqual(self.client.__class__ and core.app.test_client().get("/admin/summary.csv").status_code, 302)


if __name__ == "__main__":
    unittest.main()
