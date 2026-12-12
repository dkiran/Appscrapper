"""Unit tests for /api/apps helpers (no live HTTP server required)."""
import os
import tempfile
import unittest

from dashboard import _apps_where, _clamp_int, _truthy, collect_apps
from scraper import db


class AppsApiHelpersTest(unittest.TestCase):
    def test_clamp_and_truthy(self):
        self.assertEqual(_clamp_int("50", 100, 1, 500), 50)
        self.assertEqual(_clamp_int("9999", 100, 1, 500), 500)
        self.assertEqual(_clamp_int("nope", 100, 1, 500), 100)
        self.assertTrue(_truthy("1"))
        self.assertTrue(_truthy("yes"))
        self.assertFalse(_truthy("0"))

    def test_apps_where_parameterized(self):
        sql, params = _apps_where(with_email=True, both_stores=True, q="Acme")
        self.assertIn("support_email", sql)
        self.assertIn("both_stores = 'Yes'", sql)
        self.assertIn("LIKE ?", sql)
        self.assertEqual(len(params), 5)

    def test_collect_apps_paginates_sqlite(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            conn = db.connect(path)
            for i in range(5):
                conn.execute(
                    "INSERT INTO apps (package, app, company, support_email, both_stores, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (f"pkg.{i}", f"App {i}", "Co", "a@b.com" if i % 2 == 0 else "", "Yes" if i == 0 else "", f"2026-01-0{i+1}"),
                )
            conn.commit()

            page = collect_apps(conn, limit=2, offset=0)
            self.assertEqual(page["pagination"]["total"], 5)
            self.assertEqual(len(page["apps"]), 2)
            self.assertTrue(page["pagination"]["hasMore"])
            self.assertEqual(page["pagination"]["nextOffset"], 2)

            emailed = collect_apps(conn, with_email=True, limit=50)
            self.assertEqual(emailed["pagination"]["total"], 3)
            self.assertTrue(all(a.get("support_email") for a in emailed["apps"]))

            both = collect_apps(conn, both_stores=True, limit=50)
            self.assertEqual(both["pagination"]["total"], 1)
            conn.close()
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
